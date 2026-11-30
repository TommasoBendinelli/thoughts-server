# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Apps sign in with a username and password, invites and devices (protocol/app-sign-in.md)."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from test_agent_notes import alembic_config
from test_multi_library import other_entry, write_registry

from alembic import command
from thoughts_server.api import create_app
from thoughts_server.auth import create_device
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import Base, Device, LoginDevice, WebLogin
from thoughts_server.multi_library import LibraryRouter

APP = {"Authorization": "Bearer test-token"}
PASSWORD = "correct horse battery"
NEW_PASSWORD = "a password of my own"
SAM_TOKEN = "sam-library-token-" + "x" * 32
SAM = {"Authorization": f"Bearer {SAM_TOKEN}"}
WRONG_PASSWORD = "Wrong username or password"
WRONG_INVITE = "This invite does not work. It may have expired or been used already; ask for a new one."


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_login(client, username="alex", password=PASSWORD, headers=APP):
    response = client.post("/v1/web/password", json={"username": username, "password": password},
                           headers=headers)
    assert response.status_code == 204, response.text


def web_login(client, username="alex", **fields):
    return client.post("/v1/web/login", json={"username": username, **(fields or {"password": PASSWORD})})


def sign_out(client, device_id: str, headers: dict) -> int:
    return client.post(f"/v1/apps/devices/{device_id}/sign-out", headers=headers).status_code


def library_of(client, token: str) -> str:
    return client.get("/v1/web/session", headers=bearer(token)).json()["library"]["id"]


def sign_in(client, platform="macos", username="alex", device_name="Alex's MacBook Pro", **credentials):
    body = {"username": username, "device_name": device_name, "platform": platform}
    body.update(credentials or {"password": PASSWORD})
    return client.post("/v1/apps/sign-in", json=body)


def signed_in(client, platform="macos", **kwargs) -> dict:
    response = sign_in(client, platform, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["devices"]


def invite(client, username="alex", headers=APP) -> dict:
    response = client.post("/v1/apps/invites", json={"username": username}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def works(client, token: str) -> bool:
    status = client.get("/v1/agent-notes", headers=bearer(token)).status_code
    assert status in (200, 401), status
    return status == 200


def stored(settings, model, key):
    database = Database(settings.database_url)
    try:
        with database.session_factory() as session:
            row = session.get(model, key)
            if row is not None:
                session.expunge(row)
            return row
    finally:
        database.close()


def test_a_desktop_gets_an_app_and_a_source_sync_device_and_a_phone_only_an_app(client, settings):
    assert "app_sign_in_v1" in client.get("/v1/ready").json()["capabilities"]
    create_login(client)
    response = sign_in(client, "macos", username="Alex", device_name="  Alex's MacBook Pro ")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["username"] == "alex" and body["library"] == {"id": "default", "name": "default"}
    assert set(body["devices"]) == {"app", "source_sync"}
    app, sync = body["devices"]["app"], body["devices"]["source_sync"]
    assert re.fullmatch(r"macos-[0-9a-f]{16}", app["device_id"])
    assert re.fullmatch(r"macos-sync-[0-9a-f]{16}", sync["device_id"])
    assert works(client, app["token"]) and works(client, sync["token"])
    for entry, name in ((app, "Alex's MacBook Pro"), (sync, "Alex's MacBook Pro (source sync)")):
        device = stored(settings, Device, entry["device_id"])
        assert device.name == name and device.enabled
        assert device.token_hash == hashlib.sha256(entry["token"].encode()).hexdigest()  # never the token
    app_row = stored(settings, LoginDevice, app["device_id"])
    sync_row = stored(settings, LoginDevice, sync["device_id"])
    assert (app_row.kind, app_row.platform, app_row.username) == ("app", "macos", "alex")
    assert app_row.app_device_id is None
    assert (sync_row.kind, sync_row.app_device_id, sync_row.name) == (
        "source_sync", app["device_id"], "Alex's MacBook Pro (source sync)")
    assert app_row.signed_out_at is None
    assert stored(settings, WebLogin, "alex").last_login_at is not None

    for platform in ("android", "ios"):
        phone = signed_in(client, platform, device_name="Alex's phone")
        assert set(phone) == {"app"}
        assert re.fullmatch(rf"{platform}-[0-9a-f]{{16}}", phone["app"]["device_id"])
        assert works(client, phone["app"]["token"])
    for platform in ("windows", "linux"):
        assert set(signed_in(client, platform)) == {"app", "source_sync"}


def test_wrong_passwords_are_refused_alike_and_counted_with_web_logins(client):
    create_login(client)
    for username, password in (("alex", "not the password"), ("nobody", PASSWORD)):
        response = sign_in(client, username=username, password=password)
        assert response.status_code == 401
        assert response.json() == {"detail": WRONG_PASSWORD}
        assert response.headers["cache-control"] == "no-store"
    # Five failures per address, web logins and app sign-ins together.
    for _ in range(2):
        assert web_login(client, password="nope nope nope").status_code == 401
    assert sign_in(client, password="still not it").status_code == 401
    locked = sign_in(client)
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    assert web_login(client).status_code == 429


def test_twenty_failures_for_one_username_lock_it_from_every_address(client):
    create_login(client)
    create_login(client, username="robin")
    # Four failures from each of five addresses: no address is locked, the username is.
    for address in range(5):
        elsewhere = TestClient(client.app, client=(f"192.0.2.{address + 1}", 50000))
        for _ in range(4):
            assert sign_in(elsewhere, password="not the password").status_code == 401
    fresh = TestClient(client.app, client=("192.0.2.99", 50000))
    locked = sign_in(fresh)
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    assert sign_in(fresh, username="robin").status_code == 200


def test_fields_are_checked_before_any_password_and_not_counted(client):
    create_login(client)
    cases = [
        ({"platform": "web"}, "platform"),
        ({"platform": None}, "platform"),
        ({"device_name": "   "}, "device_name"),
        ({"device_name": "x" * 65}, "device_name"),
        ({"device_name": "Alex\nMac"}, "control characters"),
        ({"device_name": "Alex‮Mac"}, "control characters"),
        ({"username": "a"}, "username"),
        ({"username": None}, "username"),
        ({"invite": "x" * 43, "new_password": NEW_PASSWORD}, "not both"),
        ({"password": None}, "password"),
        ({"password": None, "invite": "x" * 43}, "new_password"),
        ({"password": None, "invite": "x" * 43, "new_password": "short"}, "new_password"),
        ({"new_password": NEW_PASSWORD}, "new_password"),
    ]
    for change, word in cases:
        body = {"username": "alex", "password": PASSWORD, "device_name": "Alex's Mac", "platform": "macos",
                **change}
        response = client.post("/v1/apps/sign-in", json=body)
        assert response.status_code == 422, (change, response.text)
        assert word in response.json()["detail"], (change, response.json())
    # None of them counted toward the lockout; emoji names (with joiners) are names.
    assert sign_in(client, device_name="Alex’s \U0001F468‍\U0001F4BB Mac").status_code == 200


def test_an_invite_creates_the_login_which_signs_in_only_with_it_and_then_with_its_password(client, settings):
    before = datetime.now(UTC)
    answer = invite(client, "Alex")
    code = answer["invite"]
    assert answer["username"] == "alex" and re.fullmatch(r"[A-Za-z0-9_-]{43}", code)
    expires = datetime.fromisoformat(answer["expires_at"].replace("Z", "+00:00"))
    assert answer["expires_at"].endswith("Z")
    week = timedelta(days=7)
    assert before + week - timedelta(seconds=2) <= expires <= datetime.now(UTC) + week
    # The link carries the invite only in its fragment, which a browser never sends.
    assert answer["link"] == (
        f"http://testserver/app/connect.html#server=http%3A%2F%2Ftestserver&username=alex&invite={code}")
    login = stored(settings, WebLogin, "alex")
    assert login.password_hash == "!" and login.invite_hash == hashlib.sha256(code.encode()).hexdigest()
    assert code not in repr(vars(login))
    # No password yet: nothing signs in but the invite.
    assert sign_in(client, password="!").status_code == 401
    assert sign_in(client, password="").status_code == 401
    devices = signed_in(client, "android", device_name="Alex's Pixel", invite=code, new_password=NEW_PASSWORD)
    assert works(client, devices["app"]["token"])
    login = stored(settings, WebLogin, "alex")
    assert login.invite_hash is None and login.invite_expires_at is None
    assert login.password_hash.startswith("scrypt$")
    # The invite is used up; the chosen password signs in, in apps and in the browser.
    again = sign_in(client, invite=code, new_password="yet another password")
    assert again.status_code == 401 and again.json() == {"detail": WRONG_INVITE}
    assert sign_in(client, password=NEW_PASSWORD).status_code == 200
    assert web_login(client, password=NEW_PASSWORD).status_code == 200


def test_a_new_invite_replaces_the_old_one_and_the_password_works_until_it_is_used(client):
    create_login(client)
    session = web_login(client).json()["token"]
    first = invite(client)["invite"]
    second = invite(client)["invite"]
    assert first != second
    assert sign_in(client).status_code == 200  # the password still works
    refused = sign_in(client, invite=first, new_password=NEW_PASSWORD)
    assert refused.status_code == 401 and refused.json() == {"detail": WRONG_INVITE}
    assert sign_in(client, invite=second, new_password=NEW_PASSWORD).status_code == 200
    assert sign_in(client).status_code == 401  # the old password is replaced
    assert sign_in(client, password=NEW_PASSWORD).status_code == 200
    # A new password ends the login's web sessions, as /v1/web/password does.
    assert client.get("/v1/web/session", headers=bearer(session)).status_code == 401


def test_expired_and_wrong_invites_are_refused_alike(client, settings):
    code = invite(client)["invite"]
    for wrong in ("x" * 43, code[:-1] + ("A" if code[-1] != "A" else "B")):
        response = sign_in(client, invite=wrong, new_password=NEW_PASSWORD)
        assert response.status_code == 401 and response.json() == {"detail": WRONG_INVITE}
    unknown = sign_in(client, username="nobody", invite=code, new_password=NEW_PASSWORD)
    assert unknown.json() == {"detail": WRONG_INVITE}
    database = Database(settings.database_url)
    with database.session_factory() as db:
        db.get(WebLogin, "alex").invite_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    database.close()
    expired = sign_in(client, invite=code, new_password=NEW_PASSWORD)
    assert expired.status_code == 401 and expired.json() == {"detail": WRONG_INVITE}
    assert stored(settings, WebLogin, "alex").password_hash == "!"


def test_the_web_login_accepts_an_invite_and_a_new_password(client):
    code = invite(client)["invite"]
    both = web_login(client, password=PASSWORD, invite=code, new_password=NEW_PASSWORD)
    assert both.status_code == 422
    missing = web_login(client, invite=code)
    assert missing.status_code == 422 and "new_password" in missing.json()["detail"]
    response = web_login(client, invite=code, new_password=NEW_PASSWORD)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["username"] == "alex" and body["device_id"].startswith("web-")
    assert client.get("/v1/web/session", headers=bearer(body["token"])).json()["web"] is True
    reused = web_login(client, invite=code, new_password=NEW_PASSWORD)
    assert reused.status_code == 401 and reused.json() == {"detail": WRONG_INVITE}
    assert web_login(client, password=NEW_PASSWORD).status_code == 200
    assert sign_in(client, password=NEW_PASSWORD).status_code == 200


def test_invites_need_a_device_that_is_not_a_web_session(client):
    create_login(client)
    web = web_login(client).json()["token"]
    refused = client.post("/v1/apps/invites", json={"username": "robin"}, headers=bearer(web))
    assert refused.status_code == 403
    assert client.post("/v1/apps/invites", json={"username": "robin"}).status_code == 401
    assert client.post("/v1/apps/invites", json={"username": "No Way!"}, headers=APP).status_code == 422
    # An app that signed in is a device of the Library like any other.
    app = signed_in(client)["app"]["token"]
    assert client.post("/v1/apps/invites", json={"username": "robin"}, headers=bearer(app)).status_code == 200


def test_invite_links_use_the_configured_public_address(settings):
    configured = replace(settings, public_base_url="https://thoughts.example.org",
                         public_base_url_configured=True)
    with TestClient(create_app(configured), base_url="http://127.0.0.1:8080") as client:
        answer = invite(client)
    link = urlsplit(answer["link"])
    assert (link.scheme, link.netloc, link.path, link.query) == (
        "https", "thoughts.example.org", "/app/connect.html", "")
    assert parse_qs(link.fragment) == {"server": ["https://thoughts.example.org"], "username": ["alex"],
                                       "invite": [answer["invite"]]}


def test_devices_lists_signed_in_apps_and_open_web_sessions_newest_first(client):
    create_login(client)
    create_login(client, username="robin")
    mac = signed_in(client, "macos")
    phone = signed_in(client, "android", device_name="Alex's Pixel")
    web = web_login(client, "robin").json()
    response = client.get("/v1/apps/devices", headers=bearer(phone["app"]["token"]))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    listed = response.json()["devices"]
    assert [entry["device_id"] for entry in listed] == [web["device_id"], phone["app"]["device_id"],
                                                        mac["app"]["device_id"]]
    assert [(entry["kind"], entry["platform"], entry["username"]) for entry in listed] == [
        ("web", "web", "robin"), ("app", "android", "alex"), ("app", "macos", "alex")]
    assert [entry["name"] for entry in listed] == [
        "Web browser (robin)", "Alex's Pixel", "Alex's MacBook Pro"]
    assert [entry["current"] for entry in listed] == [False, True, False]
    for entry in listed:
        assert set(entry) == {"device_id", "name", "platform", "kind", "username", "created_at",
                              "last_seen_at", "signed_out_at", "current"}
        assert entry["created_at"].endswith("Z")
        assert entry["last_seen_at"] is None and entry["signed_out_at"] is None
    # The source_sync device goes with its app: asking with it marks the Mac.
    from_sync = client.get("/v1/apps/devices", headers=bearer(mac["source_sync"]["token"])).json()["devices"]
    assert [entry["current"] for entry in from_sync] == [False, False, True]
    # A device given out as a token is not listed, and is the current one of nothing.
    from_token = client.get("/v1/apps/devices", headers=APP).json()["devices"]
    assert len(from_token) == 3 and not any(entry["current"] for entry in from_token)
    assert client.get("/v1/apps/devices").status_code == 401


def test_signing_out_disables_the_app_and_its_source_sync_device(client, settings):
    create_login(client)
    mac = signed_in(client, "macos")
    phone = signed_in(client, "android", device_name="Alex's Pixel")
    mac_id = mac["app"]["device_id"]
    for unlisted in (mac["source_sync"]["device_id"], "second-device", "macos-0000000000000000"):
        assert sign_out(client, unlisted, bearer(phone["app"]["token"])) == 404
    assert sign_out(client, mac_id, bearer(phone["app"]["token"])) == 204
    assert not works(client, mac["app"]["token"]) and not works(client, mac["source_sync"]["token"])
    for device_id in (mac_id, mac["source_sync"]["device_id"]):
        assert stored(settings, LoginDevice, device_id).signed_out_at is not None
        assert stored(settings, Device, device_id).enabled is False
    listed = client.get("/v1/apps/devices", headers=APP).json()["devices"]
    assert [entry["device_id"] for entry in listed] == [phone["app"]["device_id"]]
    assert sign_out(client, mac_id, APP) == 404
    # A device signs itself out.
    assert sign_out(client, phone["app"]["device_id"], bearer(phone["app"]["token"])) == 204
    assert not works(client, phone["app"]["token"])
    # The login itself still signs in.
    assert sign_in(client).status_code == 200


def test_a_web_session_signs_out_only_its_own_logins_devices(client):
    create_login(client)
    create_login(client, username="robin")
    mac = signed_in(client, "macos")
    robin_phone = signed_in(client, "android", username="robin", device_name="Robin's phone")
    alex_web = web_login(client).json()
    alex_other_web = web_login(client).json()
    robin_web = web_login(client, "robin").json()
    as_alex = bearer(alex_web["token"])
    assert sign_out(client, robin_phone["app"]["device_id"], as_alex) == 403
    assert sign_out(client, robin_web["device_id"], as_alex) == 403
    assert works(client, robin_phone["app"]["token"]) and works(client, robin_web["token"])
    assert sign_out(client, mac["app"]["device_id"], as_alex) == 204
    assert not works(client, mac["source_sync"]["token"])
    assert sign_out(client, alex_other_web["device_id"], as_alex) == 204
    assert not works(client, alex_other_web["token"])
    # Robin's session signs itself out; an app (not a web session) signs out anyone's device.
    assert sign_out(client, robin_web["device_id"], bearer(robin_web["token"])) == 204
    assert sign_out(client, alex_web["device_id"], bearer(robin_phone["app"]["token"])) == 204
    assert not works(client, alex_web["token"])


def test_no_token_or_invite_is_logged(client, caplog):
    caplog.set_level(logging.DEBUG)
    code = invite(client)["invite"]
    devices = signed_in(client, invite=code, new_password=NEW_PASSWORD)
    web = web_login(client, password=NEW_PASSWORD).json()
    sign_in(client, password="wrong password!")
    secrets = [code, NEW_PASSWORD, web["token"], devices["app"]["token"], devices["source_sync"]["token"]]
    assert caplog.text  # the request log ran
    for secret in secrets:
        assert secret not in caplog.text


def test_the_sign_in_reads_at_most_four_kibibytes(client):
    response = client.post("/v1/apps/sign-in", content=b'{"username": "' + b"x" * 5000 + b'"}',
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_the_connect_page_and_its_script_are_static_files_of_the_web_app(client):
    page = client.get("/app/connect.html")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "script-src 'self';" in page.headers["content-security-policy"]
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", page.text, re.S)
    assert scripts == [""] and 'src="js/connect.js"' in page.text  # no inline script
    script = client.get("/app/js/connect.js")
    assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")
    assert "thoughts://connect?" in script.text
    assert "github.com/TommasoBendinelli/thoughts-desktop/releases" in script.text


@pytest.fixture
def sam_libraries(settings, tmp_path):
    registry = write_registry(tmp_path / "libraries.json", [other_entry(tmp_path, "sam")])
    libraries = all_library_settings(settings, registry)
    libraries[1].ensure_directories()
    database = Database(libraries[1].database_url)
    database.create_schema()
    with database.session_factory() as session:
        create_device(session, "sam-android", "Sam's phone", SAM_TOKEN)
    database.close()
    return libraries, registry


def test_a_sign_in_goes_to_the_library_that_holds_the_username(sam_libraries):
    libraries, _registry = sam_libraries
    with TestClient(LibraryRouter(libraries, refresh_seconds=0)) as router:
        create_login(router, username="alex", headers=APP)
        code = invite(router, "sam", headers=SAM)["invite"]
        sam = signed_in(router, "android", username="sam", device_name="Sam's tablet", invite=code,
                        new_password=NEW_PASSWORD)
        assert library_of(router, sam["app"]["token"]) == "sam"
        # Even with another Library's token in the request, the username decides.
        response = router.post("/v1/apps/sign-in", headers=SAM, json={
            "username": "alex", "password": PASSWORD, "device_name": "Alex's Mac", "platform": "macos"})
        assert response.status_code == 200 and response.json()["library"]["id"] == "default"
        alex = response.json()["devices"]
        assert library_of(router, alex["app"]["token"]) == "default"
        # Each Library lists only its own devices.
        sams = router.get("/v1/apps/devices", headers=bearer(sam["app"]["token"])).json()["devices"]
        assert [entry["username"] for entry in sams] == ["sam"]
        alexs = router.get("/v1/apps/devices", headers=APP).json()["devices"]
        assert [entry["username"] for entry in alexs] == ["alex"]
        # A username belongs to one Library.
        assert router.post("/v1/apps/invites", json={"username": "sam"}, headers=APP).status_code == 409
        assert router.post("/v1/apps/invites", json={"username": "alex"}, headers=SAM).status_code == 409
        assert sign_in(router, username="sam", password="not sam's password").status_code == 401
        assert sign_in(router, username="nobody").status_code == 401
        # A username in two Libraries signs in to neither.
        create_login(router, username="alex", headers=SAM)
        router.app.logins.refresh()
        assert sign_in(router).status_code == 401


def test_thoughts_admin_invite_prints_the_link_for_a_library(sam_libraries, settings, monkeypatch, capsys):
    from thoughts_server.cli import admin_main

    libraries, registry = sam_libraries
    saved = dict(os.environ)
    try:
        os.environ.update({
            "THOUGHTS_DATABASE_URL": settings.database_url,
            "THOUGHTS_STATE_ROOT": str(settings.state_root),
            "THOUGHTS_OBJECT_ROOT": str(settings.object_root),
            "THOUGHTS_WORKTREE_ROOT": str(settings.worktree_root),
            "THOUGHTS_LIBRARIES_FILE": str(registry),
            "THOUGHTS_PUBLIC_BASE_URL": "https://thoughts.example.org",
        })
        monkeypatch.setattr(sys, "argv", ["thoughts-admin", "--library", "sam", "invite", "Sam"])
        admin_main()
        captured = capsys.readouterr()
        link = captured.out.strip()
        assert link.startswith("https://thoughts.example.org/app/connect.html"
                               "#server=https%3A%2F%2Fthoughts.example.org&username=sam&invite=")
        code = parse_qs(urlsplit(link).fragment)["invite"][0]
        assert code not in captured.err and "valid until" in captured.err
        assert stored(libraries[1], WebLogin, "sam").invite_hash == hashlib.sha256(code.encode()).hexdigest()
        # The same username from the default Library is refused, as POST /v1/apps/invites answers 409.
        os.environ.clear()
        os.environ.update(saved)
        for name in ("THOUGHTS_DATABASE_URL", "THOUGHTS_STATE_ROOT", "THOUGHTS_OBJECT_ROOT",
                     "THOUGHTS_WORKTREE_ROOT"):
            os.environ[name] = str(getattr(settings, name.removeprefix("THOUGHTS_").lower()))
        os.environ["THOUGHTS_LIBRARIES_FILE"] = str(registry)
        default = Database(settings.database_url)
        default.create_schema()
        default.close()
        monkeypatch.setattr(sys, "argv", ["thoughts-admin", "invite", "sam"])
        with pytest.raises(SystemExit, match="another Library"):
            admin_main()
        assert stored(settings, WebLogin, "sam") is None
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_migration_0036_adds_and_drops_invites_and_login_devices(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("THOUGHTS_DATABASE_URL", url)
    engine = sa.create_engine(url)

    def login_columns() -> set[str]:
        return {column["name"] for column in sa.inspect(engine).get_columns("web_logins")}

    def tables() -> set[str]:
        return set(sa.inspect(engine).get_table_names())

    def add_login(username: str) -> None:
        with engine.begin() as connection:  # what the previous version writes
            connection.execute(sa.text(
                "insert into web_logins (username, password_hash, enabled, created_at, updated_at) "
                "values (:name, 'scrypt$1$8$1$c2FsdA==$aGFzaA==', 1, :at, :at)"), {
                "name": username, "at": datetime.now(UTC).isoformat(" ")})

    try:
        Base.metadata.create_all(engine)
        config = alembic_config(url)
        command.stamp(config, "0036_app_sign_in")
        command.downgrade(config, "0035_web_logins")
        assert "login_devices" not in tables()
        assert not {"invite_hash", "invite_expires_at"} & login_columns()
        add_login("alex")
        command.upgrade(config, "0036_app_sign_in")
        assert login_columns() == set(Base.metadata.tables["web_logins"].columns.keys())
        assert "login_devices" in tables()
        indexes = {index["name"] for index in sa.inspect(engine).get_indexes("login_devices")}
        assert indexes == {"ix_login_devices_username", "ix_login_devices_app_device_id"}
        assert ({column["name"] for column in sa.inspect(engine).get_columns("login_devices")}
                == set(Base.metadata.tables["login_devices"].columns.keys()))
        add_login("robin")  # the previous version still serves during a deploy
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text("select username, invite_hash from web_logins order by username")).all()
            assert [tuple(row) for row in rows] == [("alex", None), ("robin", None)]
        # Running it again over the new columns and table changes nothing.
        command.stamp(config, "0035_web_logins")
        command.upgrade(config, "0036_app_sign_in")
        # Down again keeps the logins.
        command.downgrade(config, "0035_web_logins")
        assert "login_devices" not in tables() and "invite_hash" not in login_columns()
        with engine.connect() as connection:
            assert connection.scalar(sa.text("select count(*) from web_logins")) == 2
    finally:
        engine.dispose()


def test_a_login_without_a_password_fails_the_previous_versions_check():
    from thoughts_server.web_logins import NO_PASSWORD, verify_password

    # The previous version runs verify_password on every stored hash: "!" is a wrong password there.
    assert verify_password("!", NO_PASSWORD) is False and verify_password("", NO_PASSWORD) is False

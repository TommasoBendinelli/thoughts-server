# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The server's admin page (protocol/server-admin.md, server_admin.py)."""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_app_sign_in import PASSWORD, bearer, create_login, signed_in, web_login, works
from test_multi_library import other_entry, write_registry

from thoughts_server import server_admin
from thoughts_server.api import create_app
from thoughts_server.auth import create_device, internal_token_hash, token_hash
from thoughts_server.cli import admin_main
from thoughts_server.config import Settings
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import Device
from thoughts_server.multi_library import LibraryRouter

ADMIN_TOKEN = "admin-token-for-tests-" + "a" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
APP = {"Authorization": "Bearer test-token"}
SAM_TOKEN = "sam-library-token-" + "y" * 32
NEW_PASSWORD = "a brand new password"
SAM_DEVICES = "/v1/admin/libraries/sam/devices"


@pytest.fixture
def admin_settings(settings: Settings) -> Settings:
    return replace(settings, admin_token_sha256=token_hash(ADMIN_TOKEN))


@pytest.fixture
def libraries(admin_settings, tmp_path, monkeypatch) -> list[Settings]:
    registry = write_registry(tmp_path / "libraries.json", [other_entry(tmp_path, "sam")])
    # The page names each Library as the registry does (libraries.library_names).
    monkeypatch.setenv("THOUGHTS_LIBRARIES_FILE", str(registry))
    listed = all_library_settings(admin_settings, registry)
    listed[1].ensure_directories()
    database = Database(listed[1].database_url)
    database.create_schema()
    with database.session_factory() as session:
        create_device(session, "sam-android", "Sam's phone", SAM_TOKEN)
        session.add(Device(id="thoughts-review-worker", name="Review worker",
                           token_hash=internal_token_hash(), enabled=True))
        session.commit()
    database.close()
    return listed


@pytest.fixture
def router(libraries):
    with TestClient(LibraryRouter(libraries, refresh_seconds=0, project_links={"enabled": False})) as client:
        create_login(client, username="sam", headers=bearer(SAM_TOKEN))
        yield client


def library(router, library_id: str) -> dict:
    response = router.get(f"/v1/admin/libraries/{library_id}", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def devices_of(router, library_id: str) -> dict[str, dict]:
    return {entry["device_id"]: entry for entry in library(router, library_id)["devices"]}


def test_without_an_admin_token_there_is_no_admin_page(client):
    assert client.get("/v1/admin/libraries", headers=ADMIN).status_code == 404
    assert server_admin.CAPABILITY not in client.get("/v1/health").json()["capabilities"]


def test_wrong_tokens_are_refused_and_five_lock_the_address_out(router):
    # A device token is no admin token, nor is no token.
    assert router.get("/v1/admin/libraries", headers=APP).status_code == 401
    assert router.get("/v1/admin/libraries").status_code == 401
    for _ in range(2):
        assert router.get("/v1/admin/libraries", headers=bearer("wrong-" + "b" * 40)).status_code == 401
    locked = router.get("/v1/admin/libraries", headers=bearer("wrong-" + "c" * 40))
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    # Locked out, even with the right token, until the lockout ends.
    assert router.get("/v1/admin/libraries", headers=ADMIN).status_code == 429


def test_the_page_lists_every_library_with_its_people_devices_and_numbers(router):
    response = router.get("/v1/admin/libraries", headers=ADMIN)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [entry["library_id"] for entry in body["libraries"]] == ["default", "sam"]
    default, sam = body["libraries"]
    assert default["default"] and default["name"] == server_admin.OWN_LIBRARY_NAME
    assert sam["name"] == "Sam" and sam["people"] == ["sam"] and sam["error"] is None
    # The bootstrap devices of the default Library and Sam's phone; never the server's own devices.
    assert default["stats"]["devices"] == 2 and sam["stats"]["devices"] == 1
    assert set(sam["stats"]) >= {"projects", "documents", "review_cards", "notes", "stored_bytes"}
    assert body["totals"]["libraries"] == 2 and body["totals"]["people"] == 1
    assert body["can_add_people"] is False  # no THOUGHTS_ACCOUNT_LIBRARIES_FILE
    # Only the server's own Library announces the page.
    assert server_admin.CAPABILITY in router.get("/v1/health", headers=APP).json()["capabilities"]
    sams = router.get("/v1/health", headers=bearer(SAM_TOKEN)).json()["capabilities"]
    assert server_admin.CAPABILITY not in sams
    assert router.get("/v1/admin/libraries/nobody", headers=ADMIN).status_code == 404


def test_a_library_lists_its_logins_and_devices_by_kind(router):
    phone = signed_in(router, "android", username="sam", device_name="Sam's Pixel")["app"]
    detail = library(router, "sam")
    assert [login["username"] for login in detail["logins"]] == ["sam"]
    login = detail["logins"][0]
    assert login["has_password"] and login["enabled"] and login["apps"] == 1 and not login["invite_open"]
    devices = {entry["device_id"]: entry for entry in detail["devices"]}
    token_device = devices["sam-android"]
    assert token_device["kind"] == "token" and token_device["actions"] == ["rotate", "revoke"]
    assert devices[phone["device_id"]]["kind"] == "app" and devices[phone["device_id"]]["username"] == "sam"
    assert devices[phone["device_id"]]["actions"] == ["revoke"]
    worker = devices["thoughts-review-worker"]
    assert worker["kind"] == "server" and worker["actions"] == []
    for action in ("rotate", "revoke", "enable"):
        refused = router.post(f"{SAM_DEVICES}/thoughts-review-worker/{action}", headers=ADMIN)
        assert refused.status_code == 409, action
    # A signed-in app gets its token by signing in: no new token for it.
    assert router.post(f"{SAM_DEVICES}/{phone['device_id']}/rotate", headers=ADMIN).status_code == 409


def test_a_new_device_token_works_at_once_and_rotate_revoke_and_enable_act_on_it(router):
    made = router.post("/v1/admin/libraries/sam/devices", headers=ADMIN, json={"name": "Sam's laptop"})
    assert made.status_code == 201, made.text
    device_id, token = made.json()["device_id"], made.json()["token"]
    assert device_id.startswith("admin-") and works(router, token)
    rotated = router.post(f"/v1/admin/libraries/sam/devices/{device_id}/rotate", headers=ADMIN)
    assert rotated.status_code == 200
    new_token = rotated.json()["token"]
    assert not works(router, token) and works(router, new_token)
    assert router.post(f"{SAM_DEVICES}/{device_id}/revoke", headers=ADMIN).status_code == 204
    assert not works(router, new_token)
    assert devices_of(router, "sam")[device_id]["actions"] == ["rotate", "enable"]
    assert router.post(f"{SAM_DEVICES}/{device_id}/enable", headers=ADMIN).status_code == 204
    assert works(router, new_token)
    # A chosen ID is kept; a taken one, or one of the server's own, is refused.
    named = router.post("/v1/admin/libraries/sam/devices", headers=ADMIN,
                        json={"name": "Desk", "device_id": "sam-desk"})
    assert named.status_code == 201 and named.json()["device_id"] == "sam-desk"
    assert router.post("/v1/admin/libraries/sam/devices", headers=ADMIN,
                       json={"name": "Desk", "device_id": "sam-desk"}).status_code == 409
    assert router.post("/v1/admin/libraries/sam/devices", headers=ADMIN,
                       json={"name": "x", "device_id": "thoughts-passage-check"}).status_code == 422


def test_a_new_password_signs_in_and_ends_the_logins_other_sessions(router):
    assert router.post("/v1/admin/libraries/sam/logins/sam/invite", headers=ADMIN).status_code == 200
    old = web_login(router, "sam")
    assert old.status_code == 200, old.text
    browser = old.json()["token"]
    phone = signed_in(router, "android", username="sam", device_name="Sam's Pixel")["app"]
    assert router.post("/v1/admin/libraries/sam/logins/sam/password", headers=ADMIN,
                       json={"password": "short"}).status_code == 422
    changed = router.post("/v1/admin/libraries/sam/logins/sam/password", headers=ADMIN,
                          json={"password": NEW_PASSWORD})
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"username": "sam", "web_sessions_closed": 1, "apps_signed_out": 0}
    assert not library(router, "sam")["logins"][0]["invite_open"]  # the earlier link ends
    assert not works(router, browser) and works(router, phone["token"])
    assert web_login(router, "sam").status_code == 401  # the old password
    assert web_login(router, "sam", password=NEW_PASSWORD).status_code == 200
    # With sign_out_apps the apps signed in with the login are signed out too.
    again = router.post("/v1/admin/libraries/sam/logins/sam/password", headers=ADMIN,
                        json={"password": PASSWORD, "sign_out_apps": True})
    assert again.json()["apps_signed_out"] == 1 and not works(router, phone["token"])
    assert router.post("/v1/admin/libraries/sam/logins/nobody/password", headers=ADMIN,
                       json={"password": NEW_PASSWORD}).status_code == 404


def test_a_sign_in_link_lets_the_person_choose_a_password(router):
    response = router.post("/v1/admin/libraries/sam/logins/sam/invite", headers=ADMIN)
    assert response.status_code == 200, response.text
    link = urlsplit(response.json()["invite_link"])
    assert link.path == "/app/connect.html"
    fields = parse_qs(link.fragment)
    assert fields["username"] == ["sam"]
    assert library(router, "sam")["logins"][0]["invite_open"]
    devices = signed_in(router, "macos", username="sam", device_name="Sam's Mac", invite=fields["invite"][0],
                        new_password=NEW_PASSWORD)
    assert works(router, devices["app"]["token"])


def test_bodies_larger_than_the_admin_limit_are_refused(router):
    response = router.post("/v1/admin/libraries/sam/devices", headers=ADMIN,
                           json={"name": "x" * (20 * 1024)})
    assert response.status_code == 413


def test_new_person_makes_a_library_served_at_once(admin_settings, tmp_path, monkeypatch):
    monkeypatch.setenv("THOUGHTS_ACCOUNT_LIBRARIES_FILE", str(tmp_path / "accounts" / "accounts.json"))
    monkeypatch.delenv("THOUGHTS_ACCOUNTS_DATABASE_URL", raising=False)
    registry = write_registry(tmp_path / "libraries.json", [other_entry(tmp_path, "sam")])
    listed = all_library_settings(admin_settings, registry)
    listed[1].ensure_directories()
    database = Database(listed[1].database_url)
    database.create_schema()
    database.close()
    with TestClient(LibraryRouter(listed, refresh_seconds=60, project_links={"enabled": False})) as router:
        create_login(router, username="sam", headers=APP)  # the default Library holds sam
        assert router.get("/v1/admin/libraries", headers=ADMIN).json()["can_add_people"] is True
        taken = router.post("/v1/admin/people", headers=ADMIN, json={"username": "Sam"})
        assert taken.status_code == 409
        assert router.post("/v1/admin/people", headers=ADMIN, json={"username": "x"}).status_code == 422
        made = router.post("/v1/admin/people", headers=ADMIN, json={"username": "lena"})
        assert made.status_code == 201, made.text
        body = made.json()
        assert body["library_id"].startswith("acct-") and body["username"] == "lena"
        invite = parse_qs(urlsplit(body["invite_link"]).fragment)["invite"][0]
        devices = signed_in(router, "macos", username="lena", device_name="Lena's Mac", invite=invite,
                            new_password=NEW_PASSWORD)
        assert works(router, devices["app"]["token"])
        listed_now = router.get("/v1/admin/libraries", headers=ADMIN).json()["libraries"]
        lena = next(entry for entry in listed_now if entry["library_id"] == body["library_id"])
        assert lena["name"] == "lena" and lena["people"] == ["lena"]
        # With a password the person signs in with it at once.
        with_password = router.post("/v1/admin/people", headers=ADMIN,
                                    json={"username": "rowan", "password": NEW_PASSWORD})
        assert with_password.status_code == 201 and with_password.json()["invite_link"] is None
        assert web_login(router, "rowan", password=NEW_PASSWORD).status_code == 200


def test_a_server_of_one_library_reaches_only_itself(admin_settings):
    with TestClient(create_app(admin_settings)) as client:
        body = client.get("/v1/admin/libraries", headers=ADMIN).json()
        assert [entry["library_id"] for entry in body["libraries"]] == ["default"]
        assert body["can_add_people"] is False
        assert client.post("/v1/admin/people", headers=ADMIN, json={"username": "lena"}).status_code == 503
        assert server_admin.CAPABILITY in client.get("/v1/health").json()["capabilities"]


def test_the_server_devices_are_the_modules_own():
    from thoughts_server import (
        anchoring,
        client_review_sources,
        document_deletion,
        document_moves,
        library_projects,
        logical_comments,
        migrate_source_folder_names,
        pending_card_moves,
        project_links,
        reading_overlays,
        review_card_merge,
        review_drafts,
        review_passage_check,
        review_reanchor,
        review_source_delete,
        source_document_moves,
        stale_conflicts,
    )
    from thoughts_server.auth import _GUESSABLE_INTERNAL_TOKENS

    named = {
        anchoring.SYSTEM_DEVICE_ID, client_review_sources.DEVICE, document_deletion.SYSTEM_DEVICE_ID,
        document_moves.DEVICE, library_projects.SYSTEM_DEVICE, logical_comments.SYSTEM_DEVICE_ID,
        migrate_source_folder_names.DEVICE, pending_card_moves.DEVICE_ID, reading_overlays.DEVICE_ID,
        review_card_merge.DEVICE_ID, review_drafts.SERVER_DEVICE_ID, review_passage_check.DEVICE_ID,
        review_reanchor.SYSTEM_DEVICE_ID, review_source_delete.DEVICE_ID, source_document_moves.DEVICE,
        stale_conflicts.RECHECK_DEVICE, "thoughts-agent-proposals", "thoughts-agent-figures",
        *_GUESSABLE_INTERNAL_TOKENS,
    }
    assert named <= server_admin.INTERNAL_DEVICE_IDS
    assert server_admin.is_internal(project_links._link_device_id("0123456789abcdef"))
    assert not server_admin.is_internal("thoughts-mac") and not server_admin.is_internal("connector")


def test_the_admin_token_hash_comes_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("THOUGHTS_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("THOUGHTS_ADMIN_TOKEN_SHA256", token_hash(ADMIN_TOKEN).upper())
    base = Settings.base_from_env()
    assert base.admin_token_sha256 == token_hash(ADMIN_TOKEN)
    registry = write_registry(tmp_path / "libraries.json", [other_entry(tmp_path, "sam")])
    assert all_library_settings(base, registry)[1].admin_token_sha256 is None
    monkeypatch.setenv("THOUGHTS_ADMIN_TOKEN_SHA256", ADMIN_TOKEN)
    with pytest.raises(ValueError, match="64 hex digits") as refused:
        Settings.base_from_env()
    assert ADMIN_TOKEN not in str(refused.value)
    monkeypatch.delenv("THOUGHTS_ADMIN_TOKEN_SHA256")
    assert Settings.base_from_env().admin_token_sha256 is None


def test_thoughts_admin_admin_token_writes_only_the_hash(monkeypatch, tmp_path, capsys):
    env_file = tmp_path / "server.env"
    env_file.write_text("THOUGHTS_API_PORT=8080\nTHOUGHTS_ADMIN_TOKEN_SHA256=" + "0" * 64 + "\n")
    os.chmod(env_file, 0o640)
    monkeypatch.setattr(sys, "argv", ["thoughts-admin", "admin-token", "--env-file", str(env_file)])
    admin_main()
    output = capsys.readouterr()
    token = output.out.strip()
    assert len(token) >= 40 and token not in output.err
    lines = env_file.read_text().splitlines()
    assert lines == ["THOUGHTS_API_PORT=8080", f"THOUGHTS_ADMIN_TOKEN_SHA256={token_hash(token)}"]
    assert token not in env_file.read_text()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640
    # Without --env-file it prints the line to put there.
    monkeypatch.setattr(sys, "argv", ["thoughts-admin", "admin-token"])
    admin_main()
    output = capsys.readouterr()
    assert f"THOUGHTS_ADMIN_TOKEN_SHA256={token_hash(output.out.strip())}" in output.err

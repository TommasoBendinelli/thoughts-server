# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Sharing a Project from the apps (protocol/project-links.md 14, project_sharing_v1)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_project_links import MEMBER, MEMBER_TOKEN, OWNER, PROJECT_ID, _entry, _shared_project, handles

from thoughts_server.auth import create_device
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import LibraryClaim, ProjectLink, ProjectShareInvitation, WebLogin
from thoughts_server.multi_library import LibraryRouter
from thoughts_server.project_sharing import CAPABILITY, MANY_CAPABILITY, ProjectSharing
from thoughts_server.web_logins import issue_invite

PASSWORD = "a long enough password"


@pytest.fixture
def libraries(settings, tmp_path):
    """The owner's default Library (taylor), the member's (dana) and a prepared spare (spare-1)."""
    base = replace(settings, sandbox_builds=True, docs_root=settings.worktree_root)
    registry = tmp_path / "libraries.json"
    registry.write_text(json.dumps({"libraries": [_entry(tmp_path, "dana"), _entry(tmp_path, "spare-1")]}))
    result = all_library_settings(base, registry)
    for library, username, token in zip(result, ("taylor", "dana", None), (None, MEMBER_TOKEN, None), strict=True):
        library.ensure_directories()
        database = Database(library.database_url)
        database.create_schema()
        with database.session_factory() as session:
            if token is not None:
                create_device(session, f"{username}-mac", f"{username}'s Mac", token)
            if username is not None:
                issue_invite(session, username)
            session.commit()
        database.close()
    return result


@pytest.fixture
def router(libraries):
    app = LibraryRouter(libraries, refresh_seconds=0, project_links={"enabled": False})
    with TestClient(app) as client:
        # The link service is off in these tests; the sharing service is the router's own.
        sharing = ProjectSharing(handles(client), request_builds=False)
        for library_app in client.app.apps.values():
            library_app.state.project_sharing = sharing
        yield client


def shares(client) -> dict:
    response = client.get("/v1/project-shares", params={"project_id": PROJECT_ID}, headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()


def invite(client, email="lena@example.org") -> dict:
    response = client.post("/v1/project-shares", json={"project_id": PROJECT_ID, "email": email}, headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()


def token_of(answer: dict) -> str:
    return answer["invite_url"].split("#", 1)[1]


def test_health_advertises_sharing_only_with_the_service(router, client):
    assert {CAPABILITY, MANY_CAPABILITY} <= set(router.get("/v1/health").json()["capabilities"])
    assert not {CAPABILITY, MANY_CAPABILITY} & set(client.get("/v1/health").json()["capabilities"])
    refused = client.get("/v1/project-shares", params={"project_id": PROJECT_ID}, headers={"Authorization": "Bearer test-token"})
    assert refused.status_code == 404 and refused.json()["error_code"] == "sharing_unavailable"


def test_the_owner_shares_with_a_username_lists_and_stops(router):
    _shared_project(router)
    assert shares(router)["shares"] == [] and shares(router)["name"] == "Shared math"
    shared = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "Dana"}, headers=OWNER)
    assert shared.status_code == 200, shared.text
    assert shared.json()["state"] == "shared" and shared.json()["username"] == "dana"
    [share] = shares(router)["shares"]
    assert share["username"] == "dana" and share["link_id"] == shared.json()["link_id"]
    # The same person twice is refused, naming them; the member's copy is theirs to read, not to share again.
    again = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    assert again.status_code == 409 and again.json()["error_code"] == "project_link_exists"
    assert "already shared with dana" in again.json()["detail"]
    member = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "email": "x@example.org"}, headers=MEMBER)
    assert member.status_code == 409 and member.json()["error_code"] == "project_link_exists"
    assert "taylor" in member.json()["detail"]
    assert router.get("/v1/project-shares", params={"project_id": PROJECT_ID}, headers=MEMBER).json()["shared_with_you_by"] == "taylor"
    stopped = router.delete(f"/v1/project-shares/{share['link_id']}", headers=OWNER)
    assert stopped.status_code == 200 and stopped.json()["state"] == "stopped"
    assert shares(router)["shares"] == []
    assert router.delete(f"/v1/project-shares/{share['link_id']}", headers=OWNER).status_code == 404


def test_an_unknown_username_is_refused_and_the_request_needs_one_kind(router):
    _shared_project(router)
    unknown = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "nobody"}, headers=OWNER)
    assert unknown.status_code == 404 and unknown.json()["error_code"] == "project_link_unknown_member"
    both = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "a", "email": "a@b.org"}, headers=OWNER)
    assert both.status_code == 422
    bad = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "email": "not an address"}, headers=OWNER)
    assert bad.status_code == 422 and bad.json()["error_code"] == "invalid_email"
    missing = router.post("/v1/project-shares", json={"project_id": "new:nothing", "username": "dana"}, headers=OWNER)
    assert missing.status_code == 404 and missing.json()["error_code"] == "project_link_unknown_project"


def test_an_invited_person_gets_an_account_in_a_spare_library_and_the_project(router):
    _shared_project(router)
    answer = invite(router)
    assert answer["state"] == "invited" and answer["spare_libraries"] == 1
    assert answer["invite_url"].startswith("http://testserver/app/join.html#")
    assert answer["email"]["to"] == "lena@example.org" and "Shared math" in answer["email"]["subject"]
    assert answer["invite_url"] in answer["email"]["body"] and "taylor" in answer["email"]["body"]
    [pending] = shares(router)["invitations"]
    assert pending["email"] == "lena@example.org" and pending["status"] == "pending"
    token = token_of(answer)
    # Only the secret's hash is stored.
    with handles(router)["default"].session() as session:
        stored = session.scalar(select(ProjectShareInvitation))
        assert token not in json.dumps({column: str(getattr(stored, column)) for column in stored.__table__.columns.keys()})
    looked = router.post("/v1/project-invitations/lookup", json={"token": token})
    assert looked.status_code == 200
    assert looked.json() == {"state": "pending", "project_name": "Shared math", "inviter": "taylor",
                             "expires_at": pending["expires_at"], "accepted_username": None}
    taken = router.post("/v1/project-invitations/accept", json={"token": token, "username": "dana", "password": PASSWORD})
    assert taken.status_code == 409 and taken.json()["error_code"] == "username_taken"
    short = router.post("/v1/project-invitations/accept", json={"token": token, "username": "lena", "password": "x"})
    assert short.status_code == 422 and short.json()["error_code"] == "invalid_password"
    joined = router.post("/v1/project-invitations/accept", json={"token": token, "username": "Lena", "password": PASSWORD})
    assert joined.status_code == 200, joined.text
    assert joined.json() == {"state": "joined", "username": "lena", "project_name": "Shared math", "inviter": "taylor",
                             "shared": True, "share_error": None}
    found = handles(router)
    with found["spare-1"].session() as session:
        assert session.get(LibraryClaim, 1).username == "lena"
        assert session.get(WebLogin, "lena").enabled
        assert session.scalar(select(ProjectLink)).role == "member"
    [share] = shares(router)["shares"]
    assert share["username"] == "lena" and shares(router)["invitations"] == []
    assert shares(router)["spare_libraries"] == 0
    # The invitation is spent; the new account signs in with its password.
    again = router.post("/v1/project-invitations/accept", json={"token": token, "username": "lena2", "password": PASSWORD})
    assert again.status_code == 409 and again.json()["error_code"] == "invitation_used"
    assert router.post("/v1/project-invitations/lookup", json={"token": token}).json()["state"] == "accepted"
    signed_in = router.post("/v1/web/login", json={"username": "lena", "password": PASSWORD})
    assert signed_in.status_code == 200, signed_in.text


def test_without_a_spare_library_the_person_hears_whom_to_tell(router):
    _shared_project(router)
    first = token_of(invite(router, "a@example.org"))
    # Several invitations wait at once (29 Nov 2026: a Project is shared with several people).
    invite(router, "b@example.org")
    assert [row["email"] for row in shares(router)["invitations"]] == ["a@example.org", "b@example.org"]
    # The only spare goes to a person who joins by another route (here: the admin made her login there).
    with handles(router)["spare-1"].session() as session:
        issue_invite(session, "carla")
        session.commit()
    full = router.post("/v1/project-invitations/accept", json={"token": first, "username": "anna", "password": PASSWORD})
    assert full.status_code == 503 and full.json()["error_code"] == "no_spare_library" and "taylor" in full.json()["detail"]
    # Nothing was used up: the invitation still works once a spare is prepared.
    assert router.post("/v1/project-invitations/lookup", json={"token": first}).json()["state"] == "pending"


def test_withdrawn_replaced_and_unknown_invitations(router):
    _shared_project(router)
    first = invite(router)
    replaced = invite(router)  # the same address again: the older link stops working
    assert router.post("/v1/project-invitations/lookup", json={"token": token_of(first)}).json()["state"] == "cancelled"
    [pending] = shares(router)["invitations"]
    withdrawn = router.delete(f"/v1/project-invitations/{pending['invitation_id']}", headers=OWNER)
    assert withdrawn.status_code == 200
    refused = router.post("/v1/project-invitations/accept", json={"token": token_of(replaced), "username": "lena", "password": PASSWORD})
    assert refused.status_code == 409 and refused.json()["error_code"] == "invitation_used"
    for token in ("x" * 43, "short", None):
        unknown = router.post("/v1/project-invitations/lookup", json={"token": token})
        assert unknown.status_code == 404 and unknown.json()["error_code"] == "invitation_not_found"


def _give_password(client, library: str, username: str) -> None:
    from thoughts_server.web_logins import set_password

    with handles(client)[library].session() as session:
        set_password(session, username, PASSWORD)
        session.commit()


def test_an_invited_person_with_an_account_adds_the_project_to_it(router):
    """24 Nov 2026: a second invitation asked an existing user for a new account ("username taken")."""
    _shared_project(router)
    _give_password(router, "dana", "dana")
    token = token_of(invite(router, "dana@example.org"))
    wrong = router.post("/v1/project-invitations/accept",
                        json={"token": token, "existing": True, "username": "dana", "password": "not it at all"})
    assert wrong.status_code == 401 and wrong.json()["error_code"] == "sign_in_failed"
    unknown = router.post("/v1/project-invitations/accept",
                          json={"token": token, "existing": True, "username": "nobody", "password": PASSWORD})
    assert unknown.status_code == 401 and unknown.json()["detail"] == wrong.json()["detail"]
    # The owner's own account cannot take it.
    _give_password(router, "default", "taylor")
    own = router.post("/v1/project-invitations/accept",
                      json={"token": token, "existing": True, "username": "taylor", "password": PASSWORD})
    assert own.status_code == 409 and own.json()["error_code"] == "own_project"
    assert router.post("/v1/project-invitations/lookup", json={"token": token}).json()["state"] == "pending"
    joined = router.post("/v1/project-invitations/accept",
                         json={"token": token, "existing": True, "username": "Dana", "password": PASSWORD})
    assert joined.status_code == 200, joined.text
    assert joined.json()["username"] == "dana" and joined.json()["shared"] and joined.json()["existing_account"]
    [share] = shares(router)["shares"]
    assert share["username"] == "dana" and shares(router)["invitations"] == []
    # No Library was made or taken for it.
    assert shares(router)["spare_libraries"] == 1
    looked = router.post("/v1/project-invitations/lookup", json={"token": token}).json()
    assert looked["state"] == "accepted" and looked["accepted_username"] == "dana"


def test_inviting_an_address_that_joined_before_shares_at_once_and_resumes(router):
    _shared_project(router)
    token = token_of(invite(router, "lena@example.org"))
    joined = router.post("/v1/project-invitations/accept", json={"token": token, "username": "lena", "password": PASSWORD})
    assert joined.status_code == 200, joined.text
    [share] = shares(router)["shares"]
    assert router.delete(f"/v1/project-shares/{share['link_id']}", headers=OWNER).status_code == 200
    # The owner invites the same address again: she has an account, so she gets the Project now,
    # into the copy she kept (the same link, live again), with no new account and no collision.
    again = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "email": "Lena@Example.org"}, headers=OWNER)
    assert again.status_code == 200, again.text
    assert again.json()["state"] == "shared" and again.json()["username"] == "lena"
    assert "email" not in again.json() and again.json()["link_id"] == share["link_id"]
    [resumed] = shares(router)["shares"]
    assert resumed["link_id"] == share["link_id"] and shares(router)["invitations"] == []
    with handles(router)["spare-1"].session() as session:
        assert session.get(ProjectLink, share["link_id"]).status == "active"
    # Someone who has the Project is not offered for it; once stopped, she is (one tap shares again).
    assert shares(router)["people"] == []
    assert router.delete(f"/v1/project-shares/{share['link_id']}", headers=OWNER).status_code == 200
    assert shares(router)["people"] == [{"username": "lena", "email": "lena@example.org"}]


def test_sharing_again_with_the_same_person_resumes_the_stopped_link(router):
    _shared_project(router)
    first = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    assert first.status_code == 200, first.text
    link_id = first.json()["link_id"]
    assert router.delete(f"/v1/project-shares/{link_id}", headers=OWNER).status_code == 200
    with handles(router)["dana"].session() as session:
        assert session.get(ProjectLink, link_id).status == "frozen"
    again = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    assert again.status_code == 200, again.text
    assert again.json()["link_id"] == link_id
    for library in ("default", "dana"):
        with handles(router)[library].session() as session:
            row = session.get(ProjectLink, link_id)
            assert row.status == "active" and row.ended_at is None and row.end_reason is None


def test_migration_0041_restores_emptied_build_inputs(tmp_path):
    import sqlalchemy as sa
    from alembic import command
    from test_agent_notes import alembic_config

    url = f"sqlite:///{tmp_path / 'restore.db'}"
    config = alembic_config(url)
    command.upgrade(config, "0040_project_sharing")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("INSERT INTO devices (id, name, token_hash, enabled, created_at) "
                                       "VALUES ('d', 'd', 'h', 1, '2026-11-01 00:00:00')"))
            for sha in ("m1", "m2", "m3", "fig", "m4", "m5"):
                connection.execute(sa.text("INSERT INTO objects (sha256, size_bytes, media_type, relative_path, created_at) "
                                           "VALUES (:s, 1, 'x', :s, '2026-11-01 00:00:00')"), {"s": sha})
            rows = [
                # a.pdf: emptied today, the earlier list is restored
                ("good-a", "a.pdf", '[{"path": "f/x.png", "sha256": "fig"}]', "m1", "2026-11-19 10:00:00"),
                ("empty-a", "a.pdf", "[]", "m2", "2026-11-24 17:13:11"),
                # b.pdf: emptied before the 24th, left alone
                ("good-b", "b.pdf", '[{"path": "f/x.png", "sha256": "fig"}]', "m3", "2026-11-01 10:00:00"),
                ("empty-b", "b.pdf", "[]", "m4", "2026-11-20 10:00:00"),
                # c.pdf: its earlier list names bytes the server no longer has, left alone
                ("gone-c", "c.pdf", '[{"path": "f/y.png", "sha256": "missing"}]', "m5", "2026-11-19 10:00:00"),
                ("empty-c", "c.pdf", "[]", "m5", "2026-11-24 17:13:11"),
            ]
            for sha, target, entries, manifest, created in rows:
                connection.execute(sa.text(
                    "INSERT INTO build_input_snapshots (sha256, schema_version, target, manifest_object_sha256, "
                    "entries_json, created_by, created_at) VALUES (:sha, 3, :t, :m, :e, 'd', :c)"),
                    {"sha": sha, "t": target, "m": manifest, "e": entries, "c": created})
        command.upgrade(config, "head")
        with engine.connect() as connection:
            newest = {
                target: connection.execute(sa.text(
                    "SELECT sha256 FROM build_input_snapshots WHERE target = :t ORDER BY created_at DESC LIMIT 1"),
                    {"t": target}).scalar()
                for target in ("a.pdf", "b.pdf", "c.pdf")
            }
        assert newest == {"a.pdf": "good-a", "b.pdf": "empty-b", "c.pdf": "empty-c"}
    finally:
        engine.dispose()


def test_migration_0040_is_the_head_and_creates_the_tables(tmp_path):
    import sqlalchemy as sa
    from alembic import command
    from alembic.script import ScriptDirectory
    from test_agent_notes import alembic_config

    assert ScriptDirectory.from_config(alembic_config("sqlite://")).get_heads() == ["0042_server_agents"]
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    engine = sa.create_engine(url)
    try:
        assert {"project_share_invitations", "library_claims"} <= set(sa.inspect(engine).get_table_names())
        command.downgrade(config, "0039_project_links")
        assert not {"project_share_invitations", "library_claims"} & set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.fixture
def accounts(monkeypatch, tmp_path):
    """A server that makes a Library for each invited person (account_libraries), without spares."""
    registry = tmp_path / "accounts" / "accounts.json"
    monkeypatch.setenv("THOUGHTS_ACCOUNT_LIBRARIES_FILE", str(registry))
    monkeypatch.delenv("THOUGHTS_ACCOUNTS_DATABASE_URL", raising=False)
    return registry


@pytest.fixture
def maker(settings, tmp_path, accounts):
    """The owner's default Library (taylor) and the member's (dana); no spare Library."""
    base = replace(settings, sandbox_builds=True, docs_root=settings.worktree_root)
    registry = tmp_path / "libraries.json"
    registry.write_text(json.dumps({"libraries": [_entry(tmp_path, "dana")]}))
    libraries = all_library_settings(base, registry)
    for library, username, token in zip(libraries, ("taylor", "dana"), (None, MEMBER_TOKEN), strict=True):
        library.ensure_directories()
        database = Database(library.database_url)
        database.create_schema()
        with database.session_factory() as session:
            if token is not None:
                create_device(session, f"{username}-mac", f"{username}'s Mac", token)
            issue_invite(session, username)
            session.commit()
        database.close()
    # Directories read again only every minute, as slowly as never in a test: a new account's first
    # sign-in and first request must not wait for that (24 Nov 2026 on PostgreSQL: 401 at once).
    app = LibraryRouter(libraries, refresh_seconds=60, project_links={"enabled": False})
    with TestClient(app) as client:
        sharing = ProjectSharing(handles(client), request_builds=False, base=libraries[0],
                                 add_library=client.app.add_library_from_thread,
                                 logins_changed=client.app.logins.expire)
        client.app.sharing = sharing
        for library_app in client.app.apps.values():
            library_app.state.project_sharing = sharing
        yield client


def test_accepting_makes_the_persons_library_without_a_restart(maker, accounts):
    """24 Nov 2026, the user: no sudo and no restart; accepting the invitation is all it takes."""
    _shared_project(maker)
    answer = invite(maker)
    assert answer["spare_libraries"] == 1000  # the server makes Libraries: no limit to show
    joined = maker.post("/v1/project-invitations/accept",
                        json={"token": token_of(answer), "username": "lena", "password": PASSWORD})
    assert joined.status_code == 200, joined.text
    assert joined.json()["shared"] is True
    [entry] = json.loads(accounts.read_text())["libraries"]
    assert entry["id"].startswith("acct-") and entry["name"] == "lena"
    assert entry["id"] in maker.app.apps  # served at once, no restart
    # The new account signs in through the same router, and its Library holds the shared Project.
    signed_in = maker.post("/v1/web/login", json={"username": "lena", "password": PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    headers = {"Authorization": "Bearer " + signed_in.json()["token"]}
    links = maker.get("/v1/project-links", headers=headers).json()["links"]
    assert [(link["role"], link["peer_username"]) for link in links] == [("member", "taylor")]
    assert [share["username"] for share in shares(maker)["shares"]] == ["lena"]
    # A second person joins the same Project into a Library of their own (29 Nov 2026: several people).
    second = invite(maker, "bert@example.org")
    joined = maker.post("/v1/project-invitations/accept",
                        json={"token": token_of(second), "username": "bert", "password": PASSWORD})
    assert joined.status_code == 200 and joined.json()["shared"] is True, joined.text
    assert len(json.loads(accounts.read_text())["libraries"]) == 2
    assert [share["username"] for share in shares(maker)["shares"]] == ["lena", "bert"]


def test_a_library_listed_by_another_process_is_served_on_the_next_request(maker, accounts, settings):
    """A Library a second process made (or the admin listed) is picked up from the registry."""
    from thoughts_server import account_libraries

    base = maker.app.libraries[0]
    made = account_libraries.create(base, "carla")
    assert made.library_id not in maker.app.apps
    maker.app._next_library_check = 0.0
    assert maker.get("/v1/health").status_code == 200
    assert made.library_id in maker.app.apps


def test_the_worker_supervisor_starts_a_child_for_a_new_library():
    from thoughts_server.library_supervisor import LibrarySupervisor

    stamps = iter([("a",), ("a",), ("b",)])
    started = []
    listed = {"default": {"X": "1"}}

    class Supervisor(LibrarySupervisor):
        def start(self, library):
            started.append(library)
            self.children[library] = type("Child", (), {"poll": lambda self: None})()

    supervisor = Supervisor(dict(listed), ["worker"], environments_now=lambda: dict(listed), stamp=lambda: next(stamps))
    supervisor.poll_once(0.0)
    assert started == ["default"]
    listed["acct-0123456789ab"] = {"X": "2"}
    supervisor.poll_once(1.0)  # before the next check: nothing new
    supervisor.poll_once(10.0)  # the registry changed: the new Library gets its child
    assert started == ["default", "acct-0123456789ab"]


def test_an_account_library_is_left_out_of_a_single_library_workers_environment(accounts, settings):
    from thoughts_server.libraries import library_environment

    assert "THOUGHTS_ACCOUNT_LIBRARIES_FILE" not in library_environment(settings)


def test_an_accounts_database_url_names_the_schema_without_a_percent(monkeypatch, tmp_path):
    """24 Nov 2026 on PostgreSQL: alembic read "%3D" of the URL as configparser interpolation and stopped."""
    from sqlalchemy.engine import make_url

    from thoughts_server import account_libraries

    executed = []

    class Engine:
        def connect(self):
            class Connection:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def execute(self, statement):
                    executed.append(str(statement))

            return Connection()

        def dispose(self):
            pass

    monkeypatch.setenv("THOUGHTS_ACCOUNTS_DATABASE_URL", "postgresql+psycopg:///thoughts_accounts")
    monkeypatch.setattr(account_libraries.sa, "create_engine", lambda *args, **kwargs: Engine())
    url = account_libraries._database_url("acct-0123456789ab", tmp_path)
    assert "%" not in url and executed == ['CREATE SCHEMA IF NOT EXISTS "lib_acct_0123456789ab"']
    assert make_url(url).query == {"options": "-csearch_path=lib_acct_0123456789ab"}


def test_the_owner_shares_one_project_with_several_people(router):
    """29 Nov 2026, the owner: "I need to share this project with multiple people."""
    _shared_project(router)
    shared = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    assert shared.status_code == 200, shared.text
    # A second person is invited while the Project is shared with the first, and a third invitation waits.
    answer = invite(router, "lena@example.org")
    assert answer["state"] == "invited"
    invite(router, "anna@example.org")
    listed = shares(router)
    assert [share["username"] for share in listed["shares"]] == ["dana"]
    assert [row["email"] for row in listed["invitations"]] == ["lena@example.org", "anna@example.org"]
    joined = router.post("/v1/project-invitations/accept",
                         json={"token": token_of(answer), "username": "lena", "password": PASSWORD})
    assert joined.status_code == 200 and joined.json()["shared"] is True, joined.text
    listed = shares(router)
    assert [share["username"] for share in listed["shares"]] == ["dana", "lena"]
    assert [row["email"] for row in listed["invitations"]] == ["anna@example.org"]
    # Each person sees who shared it with them and who else has it.
    member = router.get("/v1/project-shares", params={"project_id": PROJECT_ID}, headers=MEMBER).json()
    assert member["shared_with_you_by"] == "taylor" and member["also_shared_with"] == ["lena"]
    assert listed["also_shared_with"] == []
    # Stopping one share leaves the other.
    dana = next(share for share in listed["shares"] if share["username"] == "dana")
    assert router.delete(f"/v1/project-shares/{dana['link_id']}", headers=OWNER).status_code == 200
    listed = shares(router)
    assert [share["username"] for share in listed["shares"]] == ["lena"]
    assert listed["people"] == [{"username": "dana", "email": None}]
    # One tap gives it back to dana: two people again.
    again = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    assert again.status_code == 200 and again.json()["link_id"] == dana["link_id"]
    assert sorted(share["username"] for share in shares(router)["shares"]) == ["dana", "lena"]


def test_a_second_invitation_to_someone_who_has_the_project_is_accepted_as_shared(router):
    _shared_project(router)
    _give_password(router, "dana", "dana")
    first = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    token = token_of(invite(router, "dana@work.example.org"))
    joined = router.post("/v1/project-invitations/accept",
                         json={"token": token, "existing": True, "username": "dana", "password": PASSWORD})
    assert joined.status_code == 200, joined.text
    assert joined.json()["shared"] is True
    [share] = shares(router)["shares"]
    assert share["link_id"] == first.json()["link_id"] and shares(router)["invitations"] == []


def test_invitations_stop_at_the_limit(router, monkeypatch):
    from thoughts_server import project_sharing

    _shared_project(router)
    monkeypatch.setattr(project_sharing, "MEMBER_LIMIT", 2)
    router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "username": "dana"}, headers=OWNER)
    invite(router, "a@example.org")
    invite(router, "a@example.org")  # the same address again replaces its invitation
    refused = router.post("/v1/project-shares", json={"project_id": PROJECT_ID, "email": "b@example.org"}, headers=OWNER)
    assert refused.status_code == 409 and refused.json()["error_code"] == "project_link_limit"

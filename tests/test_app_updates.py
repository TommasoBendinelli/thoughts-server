# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Android app updates: a device of a Library uploads an APK, every device of the same Library downloads it,
and no other Library sees it (protocol/app-updates.md)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from thoughts_server.api import create_app
from thoughts_server.app_updates import KEPT_BUILDS, AppUpdateError, parse_parameters
from thoughts_server.auth import create_device
from thoughts_server.config import Settings
from thoughts_server.database import Database
from thoughts_server.libraries import LibraryEntry, all_library_settings, derive_settings, library_environment
from thoughts_server.multi_library import LibraryRouter

AUTH = {"Authorization": "Bearer test-token"}
SECOND = {"Authorization": "Bearer second-token"}
APK_TYPE = "application/vnd.android.package-archive"
# The SHA-256 of a made-up signing certificate, as apksigner prints it and as the server stores it.
SIGNING = hashlib.sha256(b"sam's test signing certificate").hexdigest()
SIGNING_PRINTED = ":".join(SIGNING[index:index + 2] for index in range(0, 64, 2)).upper()
SAM_TOKEN = "sam-library-token-" + "s" * 32
SAM = {"Authorization": f"Bearer {SAM_TOKEN}"}


def apk(tag: str, size: int = 4096) -> bytes:
    """Bytes that start as an APK (a ZIP archive) does; the server never reads further."""
    return b"PK\x03\x04" + tag.encode() + b"\x00" * size


def upload(client: TestClient, body, version_code=2147, version_name="3.0.2147", signing=SIGNING, notes=None,
           headers=AUTH, **extra):
    params = {"version_code": version_code, "version_name": version_name, "signing_sha256": signing, **extra}
    if notes is not None:
        params["notes"] = notes
    params = {key: str(value) for key, value in params.items() if value is not None}
    return client.put("/v1/app-updates/android", params=params, content=body,
                      headers={**headers, "Content-Type": APK_TYPE})


def listed(client: TestClient, headers=AUTH) -> list[dict]:
    answer = client.get("/v1/app-updates/android", headers=headers)
    assert answer.status_code == 200, answer.text
    assert answer.json()["platform"] == "android"
    return answer.json()["builds"]


def channel_folder(settings: Settings) -> Path:
    return settings.state_root / "app-updates" / "android"


def left_over_uploads(settings: Settings) -> list[str]:
    folder = channel_folder(settings)
    if not folder.is_dir():
        return []
    return [path.name for path in folder.iterdir() if path.name.startswith(".incoming-")]


def test_a_channel_nobody_uploaded_to_has_no_builds(client):
    answer = client.get("/v1/app-updates/android", headers=AUTH)
    assert answer.status_code == 200
    assert answer.json() == {"platform": "android", "builds": []}
    assert answer.headers["cache-control"] == "no-store"


def test_an_upload_is_listed_and_downloaded_by_every_device_of_the_library(settings, client):
    body = apk("first")
    sha256 = hashlib.sha256(body).hexdigest()
    sent = upload(client, body, signing=SIGNING_PRINTED, notes="Faster Sync.\nNew note bar.")
    assert sent.status_code == 201, sent.text
    record = sent.json()
    published_at = record.pop("published_at")
    assert published_at.endswith("Z") and "T" in published_at and "." not in published_at
    assert record == {
        "version_code": 2147, "version_name": "3.0.2147", "sha256": sha256, "size_bytes": len(body),
        "signing_sha256": SIGNING, "notes": "Faster Sync.\nNew note bar.",
        "url": f"/v1/app-updates/android/{sha256}.apk",
    }
    # Another device of the same Library sees it and downloads it.
    assert listed(client, SECOND) == [{**record, "published_at": published_at}]
    download = client.get(record["url"], headers=SECOND)
    assert download.status_code == 200
    assert download.content == body
    assert download.headers["content-type"] == APK_TYPE
    assert download.headers["content-length"] == str(len(body))
    assert download.headers["content-disposition"] == 'attachment; filename="Thoughts-3.0.2147.apk"'
    assert download.headers["etag"] == f'"{sha256}"'
    assert "content-encoding" not in download.headers
    # Stored as <sha256>.apk beside the index, with nothing left of the upload.
    folder = channel_folder(settings)
    assert (folder / f"{sha256}.apk").read_bytes() == body
    index = json.loads((folder / "index.json").read_text())
    assert [build["sha256"] for build in index["builds"]] == [sha256]
    assert index["builds"][0]["device_id"] == "test-device"
    assert left_over_uploads(settings) == []


def test_the_same_apk_again_is_answered_with_its_record(settings, client):
    body = apk("same")
    first = upload(client, body, version_code=10, version_name="1.0")
    assert first.status_code == 201
    again = upload(client, body, version_code=10, version_name="1.0", headers=SECOND)
    assert again.status_code == 200
    assert again.json() == first.json()
    # The same bytes are the same build, whatever the repeat says about them.
    renamed = upload(client, body, version_code=11, version_name="1.1")
    assert renamed.status_code == 200 and renamed.json() == first.json()
    assert [build["sha256"] for build in listed(client)] == [first.json()["sha256"]]
    assert left_over_uploads(settings) == []


def test_a_version_not_newer_than_the_newest_is_refused(settings, client):
    assert upload(client, apk("ten"), version_code=10, version_name="1.0").status_code == 201
    for version_code in (10, 9):
        refused = upload(client, apk(f"other-{version_code}"), version_code=version_code, version_name="0.9")
        assert refused.status_code == 409
        assert refused.json()["error_code"] == "version_not_newer"
        assert "10" in refused.json()["detail"]
    assert [build["version_code"] for build in listed(client)] == [10]
    assert sorted(path.name for path in channel_folder(settings).glob("*.apk")) == [
        f"{hashlib.sha256(apk('ten')).hexdigest()}.apk"]
    assert left_over_uploads(settings) == []


@pytest.mark.parametrize("body", [b"not an apk at all", b"", b"PK", b"%PDF-1.7\n" + b"\x00" * 64])
def test_a_body_that_is_not_an_apk_is_refused(settings, client, body):
    refused = upload(client, body)
    assert refused.status_code == 422
    assert refused.json()["error_code"] == "apk_invalid"
    assert listed(client) == []
    assert left_over_uploads(settings) == []


def test_an_apk_over_the_limit_is_refused(settings):
    small = replace(settings, app_updates_max_bytes=8192)
    with TestClient(create_app(small)) as client:
        # Said in Content-Length: refused before the body is read.
        declared = upload(client, apk("big", 9000))
        assert declared.status_code == 413
        assert declared.json()["error_code"] == "apk_too_large"
        # Sent in chunks without a length: refused once it passes the limit.
        chunked = upload(client, iter([apk("chunked", 4000), b"\x00" * 4000, b"\x00" * 4000]))
        assert chunked.status_code == 413
        assert chunked.json()["error_code"] == "apk_too_large"
        assert listed(client) == []
        assert left_over_uploads(small) == []
        exactly = apk("fits", 8192 - len(apk("fits", 0)))
        assert upload(client, exactly).status_code == 201


def test_an_apk_larger_than_a_json_request_passes_the_request_guard(client):
    body = apk("large", 33 * 1024 * 1024)
    sent = upload(client, body)
    assert sent.status_code == 201, sent.text
    assert sent.json()["size_bytes"] == len(body)


@pytest.mark.parametrize("change, code", [
    ({"version_code": None}, "invalid_version_code"),
    ({"version_code": "0"}, "invalid_version_code"),
    ({"version_code": "-3"}, "invalid_version_code"),
    ({"version_code": "1.5"}, "invalid_version_code"),
    ({"version_code": "abc"}, "invalid_version_code"),
    ({"version_code": str(2**31)}, "invalid_version_code"),
    ({"version_name": None}, "invalid_version_name"),
    ({"version_name": "   "}, "invalid_version_name"),
    ({"version_name": "x" * 65}, "invalid_version_name"),
    ({"version_name": "3.0\n2147"}, "invalid_version_name"),
    ({"signing": None}, "invalid_signing_sha256"),
    ({"signing": SIGNING[:62]}, "invalid_signing_sha256"),
    ({"signing": "z" * 64}, "invalid_signing_sha256"),
    ({"notes": "x" * 4001}, "invalid_notes"),
])
def test_bad_parameters_are_refused(settings, client, change, code):
    refused = upload(client, apk("parameters"), **change)
    assert refused.status_code == 422
    assert refused.json()["error_code"] == code
    assert listed(client) == []
    assert left_over_uploads(settings) == []


def test_parameters_at_their_limits_are_accepted():
    parameters = parse_parameters(str(2**31 - 1), "v" * 64, SIGNING_PRINTED, "n" * 4000)
    assert (parameters.version_code, parameters.signing_sha256) == (2**31 - 1, SIGNING)
    assert parse_parameters("1", "3.0.2147 (sam)", SIGNING.upper(), None).notes == ""
    with pytest.raises(AppUpdateError):
        parse_parameters("1", "3.0", SIGNING + "00", None)


def test_only_the_newest_three_builds_are_kept(settings, client):
    bodies = {version_code: apk(f"build-{version_code}") for version_code in range(1, KEPT_BUILDS + 2)}
    for version_code, body in bodies.items():
        sent = upload(client, body, version_code=version_code, version_name=f"3.0.{version_code}")
        assert sent.status_code == 201
    builds = listed(client)
    assert [build["version_code"] for build in builds] == [4, 3, 2]
    oldest = hashlib.sha256(bodies[1]).hexdigest()
    assert client.get(f"/v1/app-updates/android/{oldest}.apk", headers=AUTH).status_code == 404
    assert sorted(path.name for path in channel_folder(settings).glob("*.apk")) == sorted(
        f"{build['sha256']}.apk" for build in builds)


def test_a_build_is_deleted(settings, client):
    first = upload(client, apk("five"), version_code=5, version_name="1.5").json()
    mistake = upload(client, apk("six"), version_code=6, version_name="1.6").json()
    assert client.delete(f"/v1/app-updates/android/{mistake['sha256']}", headers=SECOND).status_code == 204
    assert listed(client) == [first]
    assert not (channel_folder(settings) / f"{mistake['sha256']}.apk").exists()
    assert client.get(mistake["url"], headers=AUTH).status_code == 404
    gone = client.delete(f"/v1/app-updates/android/{mistake['sha256']}", headers=AUTH)
    assert gone.status_code == 404 and gone.json()["error_code"] == "build_not_found"
    # Its version number is free again.
    assert upload(client, apk("six again"), version_code=6, version_name="1.6").status_code == 201


def test_an_unknown_build_is_not_found(client):
    unknown = client.get(f"/v1/app-updates/android/{'0' * 64}.apk", headers=AUTH)
    assert unknown.status_code == 404
    assert unknown.json()["error_code"] == "build_not_found"
    assert client.get("/v1/app-updates/android/..%2F..%2Findex.json.apk", headers=AUTH).status_code == 404
    assert client.get("/v1/app-updates/android/index.apk", headers=AUTH).status_code == 404
    assert client.delete(f"/v1/app-updates/android/{'0' * 64}", headers=AUTH).status_code == 404
    assert client.delete("/v1/app-updates/android/not-a-digest", headers=AUTH).status_code == 404


def test_a_token_of_the_library_is_needed(client):
    sha256 = upload(client, apk("token")).json()["sha256"]
    wrong = {"Authorization": "Bearer " + "w" * 40}
    for headers in ({}, wrong):
        assert client.get("/v1/app-updates/android", headers=headers).status_code == 401
        assert client.get(f"/v1/app-updates/android/{sha256}.apk", headers=headers).status_code == 401
        assert upload(client, apk("no token"), version_code=9999, headers=headers).status_code == 401
        assert client.delete(f"/v1/app-updates/android/{sha256}", headers=headers).status_code == 401
    assert len(listed(client)) == 1


def test_the_capability_is_listed(client):
    assert "app_updates_v1" in client.get("/v1/ready").json()["capabilities"]
    assert "app_updates_v1" in client.get("/v1/health").json()["capabilities"]


# ---------------------------------------------------------------- one channel per Library


@pytest.fixture
def two_libraries(settings: Settings, tmp_path: Path) -> list[Settings]:
    registry = tmp_path / "libraries.json"
    registry.write_text(json.dumps({"libraries": [{
        "id": "sam", "name": "Sam", "root": str(tmp_path / "libraries" / "sam"),
        "database_url": f"sqlite:///{tmp_path / 'libraries' / 'sam' / 'library.db'}",
    }]}), encoding="utf-8")
    libraries = all_library_settings(settings, registry)
    other = libraries[1]
    other.ensure_directories()
    database = Database(other.database_url)
    database.create_schema()
    with database.session_factory() as session:
        create_device(session, "sam-android", "Sam's phone", SAM_TOKEN)
    database.close()
    return libraries


def test_another_library_never_sees_the_channel(two_libraries):
    default, sam = two_libraries
    with TestClient(LibraryRouter(two_libraries, refresh_seconds=0)) as router:
        mine = upload(router, apk("default library"), version_code=2147)
        assert mine.status_code == 201
        sha256 = mine.json()["sha256"]
        assert listed(router, SAM) == []
        assert router.get(f"/v1/app-updates/android/{sha256}.apk", headers=SAM).status_code == 404
        assert router.delete(f"/v1/app-updates/android/{sha256}", headers=SAM).status_code == 404
        # Sam's channel is his own: an older version code is new there.
        his = upload(router, apk("sam library"), version_code=5, version_name="2.0", headers=SAM)
        assert his.status_code == 201
        assert [build["sha256"] for build in listed(router, SAM)] == [his.json()["sha256"]]
        assert [build["sha256"] for build in listed(router, AUTH)] == [sha256]
        assert router.get(his.json()["url"], headers=AUTH).status_code == 404
    assert [path.name for path in channel_folder(default).glob("*.apk")] == [f"{sha256}.apk"]
    assert [path.name for path in channel_folder(sam).glob("*.apk")] == [f"{his.json()['sha256']}.apk"]


def test_a_library_keeps_its_channel_in_its_own_state_folder(settings, tmp_path, monkeypatch):
    entry = LibraryEntry("sam", "Sam", tmp_path / "sam", "sqlite:///sam.db")
    # The default Library's channel in its state folder: Sam's in his.
    inside = replace(settings, app_updates_root=settings.state_root / "app-updates")
    assert derive_settings(inside, entry).app_updates_root == tmp_path / "sam" / "state" / "app-updates"
    # Even a channel folder named outside the state folder is never shared with another Library.
    outside = replace(settings, app_updates_root=tmp_path / "updates")
    derived = derive_settings(outside, entry)
    assert derived.app_updates_root == tmp_path / "sam" / "state" / "app-updates"
    # Sam's worker and tools, started in his environment, find the same folder.
    environment = library_environment(derived, {"THOUGHTS_APP_UPDATES_ROOT": str(tmp_path / "updates")})
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("THOUGHTS_LIBRARIES_FILE", raising=False)
    assert Settings.from_env().app_updates_root == derived.app_updates_root


def test_uploads_at_the_same_time_leave_a_consistent_channel(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from thoughts_server.app_updates import AppUpdateChannel

    channel = AppUpdateChannel(tmp_path / "app-updates")

    def publish(version_code: int) -> int:
        upload = channel.begin_upload()
        try:
            upload.write(apk(f"concurrent-{version_code}"))
            upload.finish()
            parameters = parse_parameters(str(version_code), "1.0", SIGNING, None)
            try:
                return 201 if channel.publish(upload, parameters, "sam-android")[1] else 200
            except AppUpdateError as error:
                return error.status
        finally:
            upload.discard()

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(publish, range(1, 17)))
    assert set(statuses) <= {201, 409} and 201 in statuses
    builds = channel.listing()["builds"]
    codes = [build["version_code"] for build in builds]
    assert codes == sorted(codes, reverse=True) and len(codes) <= KEPT_BUILDS and codes[0] == 16
    assert sorted(path.name for path in channel.folder.glob("*.apk")) == sorted(
        f"{build['sha256']}.apk" for build in builds)
    assert not list(channel.folder.glob(".incoming-*"))

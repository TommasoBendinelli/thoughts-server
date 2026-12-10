# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
from __future__ import annotations

import hashlib
import json

import pytest

from thoughts_server.build_inputs import (
    BuildInputError,
    latest_build_input_snapshot,
    materialize_build_input_snapshots,
    materialize_build_inputs,
    merge_build_input_snapshots,
    migrate_legacy_build_input_snapshots,
)
from thoughts_server.database import Database
from thoughts_server.models import BuildInputSnapshot, Publication
from thoughts_server.object_store import ObjectStore


def _add_publications(settings, *items: tuple[str, str]) -> None:
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    with database.session_factory() as session:
        placeholder = store.put_bytes(session, b"%PDF-placeholder", "application/pdf")
        for filename, project in items:
            session.add(
                Publication(
                    filename=filename,
                    object_sha256=placeholder.sha256,
                    size_bytes=placeholder.size_bytes,
                    project=project,
                    metadata_json={"kind": "source_linked", "project": project},
                )
            )
        session.commit()
    database.close()


def test_build_input_snapshot_is_bound_to_job_and_materializes_exact_bytes(client, auth_headers, settings):
    _add_publications(settings, ("manual.pdf", "docs-manual"))
    content = b"%PDF-1.7\ngenerated figure\n"
    digest = hashlib.sha256(content).hexdigest()
    uploaded = client.post(
        "/v1/objects",
        headers={**auth_headers, "X-Content-SHA256": digest, "Content-Type": "application/pdf"},
        content=content,
    )
    assert uploaded.status_code == 200, uploaded.text
    created = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 3,
            "target": "manual.pdf",
            "project": "docs-manual",
            "discovery_policy": "tex-closure-v1",
            "entries": [
                {
                    "path": "docs-manual/tex/generated/figure.pdf",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/pdf",
                    "role": "generated",
                }
            ],
        },
    )
    assert created.status_code == 200, created.text
    snapshot_sha256 = created.json()["sha256"]
    identities = client.get("/v1/build-input-snapshots/latest-identities", headers=auth_headers)
    assert identities.status_code == 200
    assert identities.json()["manual.pdf"] == {"target": "manual.pdf", "project": "docs-manual", "sha256": snapshot_sha256}

    build = client.post(
        "/v1/builds",
        headers=auth_headers,
        json={"target": "manual.pdf", "input_snapshot_sha256": snapshot_sha256},
    )
    assert build.status_code == 200, build.text
    assert build.json()["input_snapshot_sha256"] == snapshot_sha256

    database = Database(settings.database_url)
    with database.session_factory() as session:
        assert (
            materialize_build_inputs(
                session,
                ObjectStore(settings.object_root),
                settings.worktree_root,
                snapshot_sha256,
            )
            == 1
        )
        materialized = settings.worktree_root / "docs-manual/tex/generated/figure.pdf"
        first_mtime = materialized.stat().st_mtime_ns
        assert (
            materialize_build_inputs(
                session,
                ObjectStore(settings.object_root),
                settings.worktree_root,
                snapshot_sha256,
            )
            == 1
        )
        assert materialized.stat().st_mtime_ns == first_mtime
    database.close()
    assert (settings.worktree_root / "docs-manual/tex/generated/figure.pdf").read_bytes() == content


def test_v2_build_input_snapshot_is_rejected_by_normal_runtime(client, auth_headers):
    content = b"generated binary input"
    digest = hashlib.sha256(content).hexdigest()
    assert (
        client.post(
            "/v1/objects",
            headers={**auth_headers, "X-Content-SHA256": digest},
            content=content,
        ).status_code
        == 200
    )
    response = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 2,
            "target": "manual.pdf",
            "project": "docs-manual",
            "discovery_policy": "content-tree-v1",
            "entries": [
                {
                    "path": "docs-manual/tex/generated/input.bin",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/octet-stream",
                }
            ],
        },
    )

    assert response.status_code == 422

    v1_response = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 1,
            "target": "manual.pdf",
            "entries": [
                {
                    "path": "docs-manual/tex/generated/input.bin",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/octet-stream",
                }
            ],
        },
    )
    assert v1_response.status_code == 422


def test_explicit_migration_converts_legacy_snapshots_and_repoints_active_publication(
    client, auth_headers, settings
):
    _add_publications(settings, ("manual.pdf", "docs-manual"))
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    with database.session_factory() as session:
        build_input = store.put_bytes(
            session, b"legacy generated input", "application/octet-stream"
        )
        legacy_entries = [
            {
                "path": "docs-manual/tex/generated/input.bin",
                "sha256": build_input.sha256,
                "size_bytes": build_input.size_bytes,
                "media_type": "application/octet-stream",
            }
        ]
        legacy_manifest = (
            json.dumps(
                {
                    "schema_version": 2,
                    "target": "manual.pdf",
                    "project": "docs-manual",
                    "discovery_policy": "content-tree-v1",
                    "entries": legacy_entries,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()
        manifest_object = store.put_bytes(
            session,
            legacy_manifest,
            "application/vnd.thoughts.build-input-snapshot+json",
        )
        legacy = BuildInputSnapshot(
            sha256=manifest_object.sha256,
            schema_version=2,
            target="manual.pdf",
            project="docs-manual",
            discovery_policy="content-tree-v1",
            manifest_object_sha256=manifest_object.sha256,
            entries_json=legacy_entries,
            created_by="test-device",
        )
        session.add(legacy)
        publication = session.get(Publication, "manual.pdf")
        publication.input_snapshot_sha256 = legacy.sha256
        session.commit()

        rejected = client.post(
            "/v1/builds",
            headers=auth_headers,
            json={
                "target": "manual.pdf",
                "input_snapshot_sha256": legacy.sha256,
            },
        )
        assert rejected.status_code == 409
        assert "legacy schema" in rejected.json()["detail"]

        dry_run = migrate_legacy_build_input_snapshots(
            session, store, "test-device", commit=False
        )
        assert dry_run["historical_schema_counts"] == {"1": 0, "2": 1, "3": 0}
        assert dry_run["active_legacy_snapshots"] == 1
        assert dry_run["migrated"][0]["publication_reference_updated"] is True
        assert dry_run["migrated"][0]["to_sha256"] is None
        assert publication.input_snapshot_sha256 == legacy.sha256

        result = migrate_legacy_build_input_snapshots(
            session, store, "test-device", commit=True
        )
        replacement_sha256 = result["migrated"][0]["to_sha256"]
        assert replacement_sha256
        session.refresh(publication)
        assert publication.input_snapshot_sha256 == replacement_sha256
        assert latest_build_input_snapshot(session, "manual.pdf").sha256 == replacement_sha256
        assert session.get(BuildInputSnapshot, legacy.sha256).schema_version == 2
        with pytest.raises(BuildInputError, match="explicit migration command"):
            merge_build_input_snapshots(session, [legacy.sha256])
        assert result["legacy_importer_removable"] is False

    database.close()


def test_v2_build_input_snapshot_rejects_target_project_mismatch(client, auth_headers):
    response = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 2,
            "target": "manual.pdf",
            "project": "docs-other",
            "discovery_policy": "content-tree-v1",
            "entries": [],
        },
    )

    assert response.status_code == 422


def test_v3_build_input_snapshot_binds_roles_to_the_library_project(
    client, auth_headers, settings
):
    content = b"generated canonical input"
    digest = hashlib.sha256(content).hexdigest()
    assert (
        client.post(
            "/v1/objects",
            headers={**auth_headers, "X-Content-SHA256": digest},
            content=content,
        ).status_code
        == 200
    )
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    with database.session_factory() as session:
        pdf = store.put_bytes(session, b"%PDF-current", "application/pdf")
        session.add(
            Publication(
                filename="manual.pdf",
                object_sha256=pdf.sha256,
                size_bytes=pdf.size_bytes,
                project="docs-manual",
                metadata_json={"kind": "source_linked", "project": "docs-manual"},
            )
        )
        session.commit()
    database.close()

    response = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 3,
            "target": "manual.pdf",
            "project": "docs-manual",
            "discovery_policy": "tex-closure-v1",
            "entries": [
                {
                    "path": "docs-manual/tex/generated/input.bin",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/octet-stream",
                    "role": "generated",
                }
            ],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == 3
    assert response.json()["project"] == "docs-manual"
    assert response.json()["discovery_policy"] == "tex-closure-v1"
    assert response.json()["entries"][0]["role"] == "generated"


def test_v3_build_input_snapshot_accepts_captured_asset_in_custom_directory(client, auth_headers, settings):
    content = b"misclassified input"
    digest = hashlib.sha256(content).hexdigest()
    assert (
        client.post(
            "/v1/objects",
            headers={**auth_headers, "X-Content-SHA256": digest},
            content=content,
        ).status_code
        == 200
    )
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    with database.session_factory() as session:
        pdf = store.put_bytes(session, b"%PDF-current", "application/pdf")
        session.add(
            Publication(
                filename="manual.pdf",
                object_sha256=pdf.sha256,
                size_bytes=pdf.size_bytes,
                project="docs-manual",
            )
        )
        session.commit()
    database.close()

    response = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 3,
            "target": "manual.pdf",
            "project": "docs-manual",
            "discovery_policy": "tex-closure-v1",
            "entries": [
                {
                    "path": "docs-manual/figures/input.bin",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/octet-stream",
                    "role": "generated",
                }
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["entries"][0]["path"] == "docs-manual/figures/input.bin"


def test_html_in_source_tree_syncs_updates_and_deletions(client, auth_headers, settings):
    from thoughts_server.library_projects import _source_entries
    _add_publications(settings, ("manual.pdf", "docs-manual"))
    path = "docs-manual/tex/source/tools/my plot.html"
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    for content in (b"<!doctype html><p>First</p>", b"<!doctype html><p>Updated</p>", None):
        entries = []
        if content is not None:
            digest = hashlib.sha256(content).hexdigest()
            upload = client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest}, content=content)
            assert upload.status_code == 200
            entries = [{"path": path, "sha256": digest, "size_bytes": len(content), "role": "asset", "media_type": "text/html"}]
        response = client.post("/v1/build-input-snapshots", headers=auth_headers, json={
            "schema_version": 3, "target": "manual.pdf", "project": "docs-manual", "discovery_policy": "tex-closure-v1", "entries": entries})
        assert response.status_code == 200, response.text
        with database.session_factory() as session:
            materialize_build_inputs(session, store, settings.worktree_root, response.json()["sha256"])
        destination = settings.worktree_root / path
        if content is None:
            assert not destination.exists()
        else:
            assert destination.read_bytes() == content
            assert path in {f["id"] for location in _source_entries(settings.worktree_root, "docs-manual") for f in location["files"]}
    invalid = b"\xff"
    digest = hashlib.sha256(invalid).hexdigest()
    assert client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest}, content=invalid).status_code == 200
    response = client.post("/v1/build-input-snapshots", headers=auth_headers, json={
        "schema_version": 3, "target": "manual.pdf", "project": "docs-manual", "discovery_policy": "tex-closure-v1",
        "entries": [{"path": path, "sha256": digest, "size_bytes": 1, "role": "asset", "media_type": "text/html"}]})
    assert response.status_code == 409
    assert "UTF-8" in response.json()["detail"]
    database.close()


def test_build_rejects_input_snapshot_for_a_different_target(client, auth_headers, settings):
    _add_publications(settings, ("one.pdf", "docs-one"), ("two.pdf", "docs-two"))
    content = b"shared input"
    digest = hashlib.sha256(content).hexdigest()
    assert (
        client.post(
            "/v1/objects",
            headers={**auth_headers, "X-Content-SHA256": digest},
            content=content,
        ).status_code
        == 200
    )
    snapshot = client.post(
        "/v1/build-input-snapshots",
        headers=auth_headers,
        json={
            "schema_version": 3,
            "target": "one.pdf",
            "project": "docs-one",
            "discovery_policy": "tex-closure-v1",
            "entries": [
                {
                    "path": "docs-one/tex/generated/input.bin",
                    "sha256": digest,
                    "size_bytes": len(content),
                    "media_type": "application/octet-stream",
                    "role": "generated",
                }
            ],
        },
    ).json()

    rejected = client.post(
        "/v1/builds",
        headers=auth_headers,
        json={"target": "two.pdf", "input_snapshot_sha256": snapshot["sha256"]},
    )
    assert rejected.status_code == 409
    assert "different target" in rejected.json()["detail"]


def test_targeted_build_uses_only_its_snapshot_and_bulk_materialization_stays_deterministic(
    client, auth_headers, settings
):
    _add_publications(
        settings,
        ("one.pdf", "docs-one"),
        ("two.pdf", "docs-two"),
        ("three.pdf", "docs-one"),
    )

    def register(target: str, path: str, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        assert (
            client.post(
                "/v1/objects",
                headers={**auth_headers, "X-Content-SHA256": digest},
                content=content,
            ).status_code
            == 200
        )
        response = client.post(
            "/v1/build-input-snapshots",
            headers=auth_headers,
            json={
                "schema_version": 3,
                "target": target,
                "project": "docs-one" if target in {"one.pdf", "three.pdf"} else "docs-two",
                "discovery_policy": "tex-closure-v1",
                "entries": [
                    {
                        "path": path,
                        "sha256": digest,
                        "size_bytes": len(content),
                        "media_type": "application/octet-stream",
                        "role": "generated",
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        return response.json()["sha256"]

    first = register("one.pdf", "docs-one/tex/generated/input.bin", b"one")
    second = register("two.pdf", "docs-two/tex/generated/input.bin", b"two")
    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    targeted = client.post(
        "/v1/builds",
        headers=auth_headers,
        json={"target": "one.pdf", "request_id": "retain-linked-inputs"},
    )
    assert targeted.status_code == 200, targeted.text
    assert targeted.json()["progress"]["input_snapshot_sources"] == {"one.pdf": first}
    conflict = register("three.pdf", "docs-one/tex/generated/input.bin", b"three")
    with database.session_factory() as session:
        assert (
            materialize_build_input_snapshots(
                session,
                store,
                settings.worktree_root,
                [first, second],
            )
            == 2
        )
        assert (
            materialize_build_input_snapshots(
                session,
                store,
                settings.worktree_root,
                [first, conflict],
            )
            == 1
        )
    database.close()
    assert (settings.worktree_root / "docs-one/tex/generated/input.bin").read_bytes() == b"three"
    assert not (settings.worktree_root / "docs-two/tex/generated/input.bin").exists()


def test_permanent_materialization_defers_external_objects_and_keeps_originals(client, auth_headers, settings):
    _add_publications(settings, ("manual.pdf", "docs-manual"))
    content = b"%PDF-attachment"
    digest = hashlib.sha256(content).hexdigest()
    client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest,
                                       "Content-Type": "application/pdf"}, content=content).raise_for_status()
    result = client.post("/v1/build-input-snapshots", headers=auth_headers, json={
        "schema_version": 3, "target": "manual.pdf", "project": "docs-manual",
        "discovery_policy": "tex-closure-v1", "entries": [{"path": "third_party/paper.pdf", "sha256": digest,
            "size_bytes": len(content), "media_type": "application/pdf", "role": "external_pdf"}]})
    assert result.status_code == 200, result.text
    database = Database(settings.database_url)
    with database.session_factory() as session:
        store = ObjectStore(settings.object_root)
        snapshot = latest_build_input_snapshot(session, "manual.pdf")
        assert materialize_build_inputs(session, store, settings.worktree_root, snapshot.sha256,
                                        include_external_pdfs=False) == 0
        original = settings.worktree_root / "third_party/paper.pdf"
        assert not original.exists()
        # Existing source files must not be deleted by withdrawing old cache paths.
        original.parent.mkdir(parents=True)
        original.write_bytes(content)
        state = settings.worktree_root / ".runtime/server-build-inputs/active.json"
        state.write_text(json.dumps({"paths": ["third_party/paper.pdf"]}))
        assert materialize_build_inputs(session, store, settings.worktree_root, snapshot.sha256,
                                        include_external_pdfs=False) == 0
        assert original.read_bytes() == content
    database.close()


def test_library_sources_list_html_under_source_folder_rules(tmp_path):
    from thoughts_server.library_projects import _source_entries
    project = tmp_path / "docs-plots"
    for relative, content in {"tex/source/main.tex": "Main.\n", "tex/source/plot.html": "<p>Plot</p>",
                              "tex/source/private/hidden.html": "<p>Hidden</p>",
                              "tex/source/build/output.html": "<p>Built</p>",
                              ".ThoughtIgnore": "tex/source/private/\n"}.items():
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        (project / relative).write_text(content)
    listed = {f["relative_path"] for location in _source_entries(tmp_path, "docs-plots") for f in location["files"]}
    assert "tex/source/plot.html" in listed
    assert "tex/source/main.tex" in listed
    assert not {"tex/source/private/hidden.html", "tex/source/build/output.html"} & listed


def _set_source(settings, path: str, text: str) -> None:
    from thoughts_server.models import SourceFile

    database = Database(settings.database_url)
    store = ObjectStore(settings.object_root)
    with database.session_factory() as session:
        stored = store.put_bytes(session, text.encode(), "text/markdown; charset=utf-8")
        row = session.get(SourceFile, path)
        if row is None:
            session.add(SourceFile(path=path, revision=1, sha256=stored.sha256, object_sha256=stored.sha256,
                                   operation_id="op-" + stored.sha256[:8], deleted=False))
        else:
            row.revision += 1
            row.sha256 = row.object_sha256 = stored.sha256
        session.commit()
    database.close()


def test_a_device_that_has_not_downloaded_the_inputs_does_not_empty_the_list(client, auth_headers, settings):
    """24 Nov 2026: a computer signed in for the first time listed no inputs for every PDF, and the PDFs
    stopped building. Inputs the sources still name stay in the newest list; the device gets its own list."""
    from thoughts_server.build_inputs import latest_build_input_snapshot

    _add_publications(settings, ("notes.pdf", "docs-notes"))
    _set_source(settings, "docs-notes/markdown/source/notes.md", "# Notes\n\n![Plot](figures/plot-a.png)\n")
    figures = {}
    for name in ("plot-a.png", "plot-b.png"):
        content = f"\x89PNG {name}".encode()
        digest = hashlib.sha256(content).hexdigest()
        uploaded = client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest, "Content-Type": "image/png"},
                               content=content)
        assert uploaded.status_code == 200, uploaded.text
        figures[name] = {"path": f"docs-notes/markdown/source/figures/{name}", "sha256": digest,
                         "size_bytes": len(content), "media_type": "image/png", "role": "asset"}

    def register(*names):
        response = client.post("/v1/build-input-snapshots", headers=auth_headers, json={
            "schema_version": 3, "target": "notes.pdf", "project": "docs-notes", "discovery_policy": "source-closure-v2",
            "entries": [figures[name] for name in names]})
        assert response.status_code == 200, response.text
        return response.json()

    def newest() -> list[str]:
        database = Database(settings.database_url)
        with database.session_factory() as session:
            paths = sorted(entry["path"].rsplit("/", 1)[1] for entry in latest_build_input_snapshot(session, "notes.pdf").entries_json)
        database.close()
        return paths

    register("plot-a.png", "plot-b.png")
    assert newest() == ["plot-a.png", "plot-b.png"]
    # A new device with no figures yet: it gets its empty list back, but plot-a.png, which notes.md uses,
    # stays in the list builds use. plot-b.png, which no source names, is left out as asked.
    empty = register()
    assert empty["entries"] == []
    assert newest() == ["plot-a.png"]
    # A real removal (the source no longer uses it) goes through.
    _set_source(settings, "docs-notes/markdown/source/notes.md", "# Notes\n\nNo figure now.\n")
    register()
    assert newest() == []


def test_a_device_is_told_its_own_list_is_current_where_the_server_completed_it(client, auth_headers, settings):
    """2 Dec 2026: a computer with only a Project's text files sent the same list again for 55 PDFs on every
    publication (about a minute per accepted proposal): the server completed it with the inputs the sources
    name, and told the computer the completed list was current. Now that computer is told its own list is
    current while the completion is the PDF's newest; builds and other devices still get the completion."""
    from thoughts_server.build_inputs import latest_build_input_snapshot

    _add_publications(settings, ("notes.pdf", "docs-notes"))
    _set_source(settings, "docs-notes/markdown/source/notes.md", "# Notes\n\n![Plot](figures/plot-a.png)\n")
    content = b"\x89PNG plot-a.png"
    digest = hashlib.sha256(content).hexdigest()
    uploaded = client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest, "Content-Type": "image/png"},
                           content=content)
    assert uploaded.status_code == 200, uploaded.text
    figure = {"path": "docs-notes/markdown/source/figures/plot-a.png", "sha256": digest, "size_bytes": len(content),
              "media_type": "image/png", "role": "asset"}
    other = {"Authorization": "Bearer second-token"}

    def register(headers, entries):
        response = client.post("/v1/build-input-snapshots", headers=headers, json={
            "schema_version": 3, "target": "notes.pdf", "project": "docs-notes", "discovery_policy": "source-closure-v2",
            "entries": entries})
        assert response.status_code == 200, response.text
        return response.json()["sha256"]

    def told(headers) -> tuple[str, str, list]:
        identities = client.get("/v1/build-input-snapshots/latest-identities", headers=headers)
        latest = client.get("/v1/build-input-snapshots/latest", headers=headers, params={"target": "notes.pdf"})
        assert identities.status_code == 200 and latest.status_code == 200, (identities.text, latest.text)
        return identities.json()["notes.pdf"]["sha256"], latest.json()["sha256"], latest.json()["entries"]

    def newest() -> str:
        database = Database(settings.database_url)
        with database.session_factory() as session:
            sha256 = latest_build_input_snapshot(session, "notes.pdf").sha256
        database.close()
        return sha256

    full = register(other, [figure])
    # The device without the figure: its list is completed for builds, and it is told its own list is current.
    own = register(auth_headers, [])
    assert own != full and newest() == full
    assert told(auth_headers) == (own, own, [])
    assert told(other)[:2] == (full, full)
    # Sent again: nothing changes, and the answer stays.
    assert register(auth_headers, []) == own
    assert newest() == full and told(auth_headers)[:2] == (own, own)
    # Once another list is the newest, the device is told that one again.
    _set_source(settings, "docs-notes/markdown/source/notes.md", "# Notes\n\nNo figure now.\n")
    register(other, [])
    assert told(auth_headers)[:2] == (own, own)  # the same list as the device's own: the newest is its own
    figure_b = {**figure, "path": "docs-notes/markdown/source/figures/plot-b.png"}
    _set_source(settings, "docs-notes/markdown/source/notes.md", "# Notes\n\n![Plot](figures/plot-b.png)\n")
    changed = register(other, [figure_b])
    assert told(auth_headers)[:2] == (changed, changed)


def test_pages_a_pdf_does_not_carry_are_not_added_back(client, auth_headers, settings, monkeypatch):
    """30 Nov 2026: the Mac lists only the HTML pages a PDF carries, and the server added the folder's other
    pages back because other notes name them. The newest list never matched the Mac's, so the Mac sent
    every list again on each Sync (~1 s each). A page the PDF's last build carries, and a figure, are still
    kept for a device that has not downloaded them."""
    from thoughts_server import build_inputs
    from thoughts_server.build_inputs import latest_build_input_snapshot

    _add_publications(settings, ("notes.pdf", "docs-notes"))
    _set_source(settings, "docs-notes/tex/source/notes.tex",
                "\\includegraphics{plot.png} \\href{thoughts-html:docs-notes/tex/support/html/chart.html}{chart}\n")
    _set_source(settings, "docs-notes/tex/source/other.tex",
                "\\href{thoughts-html:docs-notes/tex/support/html/other-page.html}{other}\n")
    database = Database(settings.database_url)
    with database.session_factory() as session:
        publication = session.get(Publication, "notes.pdf")
        publication.metadata_json = {**publication.metadata_json, "html_pages": {
            "version": 1, "carries_all": False, "linked": ["docs-notes/tex/support/html/chart.html"]}}
        session.commit()
    database.close()
    inputs = {}
    for path, media_type, content in (
        ("docs-notes/tex/assets/plot.png", "image/png", b"\x89PNG plot"),
        ("docs-notes/tex/support/html/chart.html", "text/html", b"<!doctype html><p>Chart</p>\n"),
        ("docs-notes/tex/support/html/other-page.html", "text/html", b"<!doctype html><p>Other</p>\n"),
    ):
        digest = hashlib.sha256(content).hexdigest()
        uploaded = client.post("/v1/objects", headers={**auth_headers, "X-Content-SHA256": digest, "Content-Type": media_type},
                               content=content)
        assert uploaded.status_code == 200, uploaded.text
        inputs[path.rsplit("/", 1)[1]] = {"path": path, "sha256": digest, "size_bytes": len(content),
                                          "media_type": media_type, "role": "asset"}

    def register(*names):
        response = client.post("/v1/build-input-snapshots", headers=auth_headers, json={
            "schema_version": 3, "target": "notes.pdf", "project": "docs-notes", "discovery_policy": "source-closure-v2",
            "entries": [inputs[name] for name in names]})
        assert response.status_code == 200, response.text
        return response.json()

    def newest() -> tuple[str, list[str]]:
        database = Database(settings.database_url)
        with database.session_factory() as session:
            snapshot = latest_build_input_snapshot(session, "notes.pdf")
            found = snapshot.sha256, sorted(entry["path"].rsplit("/", 1)[1] for entry in snapshot.entries_json)
        database.close()
        return found

    reads = []
    names_in_sources = build_inputs._names_in_sources
    monkeypatch.setattr(build_inputs, "_names_in_sources", lambda *args: reads.append(args) or names_in_sources(*args))

    # The list the server made before: every page of the folder.
    register("plot.png", "chart.html", "other-page.html")
    # The Mac's list with the page this PDF carries: it becomes the newest as sent, without reading the sources.
    mine = register("plot.png", "chart.html")
    assert newest() == (mine["sha256"], ["chart.html", "plot.png"])
    assert reads == []
    # Sent again on the next Sync, it matches: nothing changes.
    assert register("plot.png", "chart.html")["sha256"] == mine["sha256"]
    assert newest() == (mine["sha256"], ["chart.html", "plot.png"])
    assert reads == []
    # A device that has not downloaded anything yet: the figure and the carried page stay.
    register()
    assert newest()[1] == ["chart.html", "plot.png"]

    def built(**metadata):
        database = Database(settings.database_url)
        with database.session_factory() as session:
            publication = session.get(Publication, "notes.pdf")
            publication.metadata_json = {"kind": "source_linked", "project": "docs-notes", **metadata}
            session.commit()
        database.close()

    # Built before 27 Nov 2026, the PDF carried every page whatever it linked: its record protects no page.
    built(source_resources=[{"kind": "html_attachment", "path": inputs[name]["path"]}
                            for name in ("chart.html", "other-page.html")])
    register("plot.png", "chart.html", "other-page.html")
    assert newest()[1] == ["chart.html", "other-page.html", "plot.png"]
    mine = register("plot.png", "chart.html")
    assert newest() == (mine["sha256"], ["chart.html", "plot.png"])
    # The folder's first PDF carries every page: they all stay for a device without them.
    built(html_pages={"version": 1, "carries_all": True, "linked": []})
    register("plot.png", "chart.html", "other-page.html")
    register("plot.png")
    assert newest()[1] == ["chart.html", "other-page.html", "plot.png"]

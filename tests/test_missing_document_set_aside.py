# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A listed document whose source is gone fails alone in a build's workspace.

A Sync can publish the deletion of a document's source before the change that removes the
document from its Project. A build in between found the Project listing a missing file, and
every document of the Project failed with "document input unavailable".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from thoughts_server import project_configuration as pc
from thoughts_server.builds import build_command
from thoughts_server.native_renderer import _set_aside_missing_documents, render
from thoughts_server.project_documents import project_documents
from thoughts_server.render_types import RenderError

KEPT = "0190a000-0000-4000-8000-00000000001a"
GONE = "0190a000-0000-4000-8000-00000000001b"
FOLDER_DOCUMENT = "0190a000-0000-4000-8000-00000000001f"


def configure(root: Path) -> Path:
    project = root / "docs-reviews"
    for name in ("kept.md", "gone.md"):
        path = project / "markdown/source" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n\nText.\n")
    (project / ".ThoughtIgnore").write_text(".git/\nbuild/\npdf/\n")
    projection = {"schema_version": 4, "document_id": FOLDER_DOCUMENT, "documents": [
        {"document_id": KEPT, "source": "markdown/source/kept.md", "format": "markdown", "included": True},
        {"document_id": GONE, "source": "markdown/source/gone.md", "format": "markdown", "included": True}]}
    value = pc.from_legacy({"id": "source:docs-reviews", "name": "Reviews",
                           "source_project": project.name, "documents": []}, {project.name: projection})
    pc.save(root, value)
    (root / "library").mkdir(exist_ok=True)
    (root / "library/source-project-policy.json").write_text('{"schema_version":1,"excluded_projects":[]}')
    return project


def outputs(project: Path) -> dict[str, str]:
    return {document.source: document.output for document in project_documents(project, allow_missing_inputs=True)}


def test_a_document_whose_source_is_gone_is_set_aside_alone(tmp_path):
    project = configure(tmp_path)
    names = outputs(project)
    (project / "markdown/source/gone.md").unlink()
    with pytest.raises(RenderError, match="document input unavailable: markdown/source/gone.md"):
        project_documents(project)

    failures = _set_aside_missing_documents(tmp_path, [project])

    assert [(f.pdf_filename, f.source, f.code) for f in failures] == [
        (names["markdown/source/gone.md"], "docs-reviews", "document_input_unavailable")]
    assert failures[0].message == "document input unavailable: markdown/source/gone.md"
    # The rest of the Project lists (and builds) as usual.
    assert [document.source for document in project_documents(project)] == ["markdown/source/kept.md"]
    # Only this workspace's copy of the configuration says so: the document is left out, not removed.
    saved = pc.find(tmp_path, "docs-reviews")[1]
    included = {document["document_id"]: document["included"] for document in saved["documents"]}
    assert included == {KEPT: True, GONE: False}
    # Nothing more to set aside the second time.
    assert _set_aside_missing_documents(tmp_path, [project]) == []


def test_nothing_is_set_aside_when_every_source_is_there(tmp_path):
    project = configure(tmp_path)
    before = pc.find(tmp_path, "docs-reviews")[0].read_bytes()
    assert _set_aside_missing_documents(tmp_path, [project]) == []
    assert pc.find(tmp_path, "docs-reviews")[0].read_bytes() == before


def test_a_source_linking_out_of_its_folder_is_refused_as_before(tmp_path):
    project = configure(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("Outside\n")
    gone = project / "markdown/source/gone.md"
    gone.unlink()
    gone.symlink_to(outside)
    assert _set_aside_missing_documents(tmp_path, [project]) == []
    with pytest.raises(RenderError, match="document input unavailable"):
        project_documents(project)


def test_render_reports_a_set_aside_target_and_builds_nothing_else(tmp_path, capsys):
    project = configure(tmp_path)
    names = outputs(project)
    (project / "markdown/source/gone.md").unlink()
    target = names["markdown/source/gone.md"]
    # Only the gone document was asked for: it fails alone, nothing is compiled.
    produced = render(tmp_path, tmp_path / "current_pdfs", tmp_path / "artifacts", targets=[target], jobs=1,
                      render_validation=False, prepare_comments=False, set_aside_missing_documents=True)
    assert produced == []
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("MJPDF_FAILURE")]
    assert lines == [f"MJPDF_FAILURE\t{target}\tdocs-reviews\tdocument_input_unavailable: "
                     "document input unavailable: markdown/source/gone.md"]


def test_only_a_builds_own_workspace_sets_documents_aside(settings, tmp_path):
    native = settings.model_copy(update={"renderer_backend": "native"}) if hasattr(settings, "model_copy") \
        else __import__("dataclasses").replace(settings, renderer_backend="native")
    workspace = build_command(native, "all", docs_root=tmp_path / "workspace")
    assert workspace is not None and "--set-aside-missing-documents" in workspace
    shared = build_command(native, "all")
    assert shared is None or "--set-aside-missing-documents" not in shared


def _markdown_toolchain() -> None:
    import shutil
    if shutil.which("qpdf") is None:
        pytest.skip("qpdf is required")
    try:
        import weasyprint  # noqa: F401
    except Exception as error:  # A missing system library raises OSError, not ImportError.
        pytest.skip(f"WeasyPrint is unavailable: {error}")


def test_the_rest_of_the_project_builds_when_one_source_is_gone(tmp_path, capsys):
    _markdown_toolchain()
    project = configure(tmp_path)
    names = outputs(project)
    (project / "markdown/source/gone.md").unlink()
    publication = tmp_path / "current_pdfs"
    publication.mkdir()

    # As before for a caller that does not ask: the whole Project fails.
    with pytest.raises(RenderError, match="document input unavailable"):
        render(tmp_path, publication, tmp_path / "artifacts-before", targets=None, jobs=1,
               render_validation=False, prepare_comments=False)

    produced = render(tmp_path, publication, tmp_path / "artifacts", targets=None, jobs=1,
                      render_validation=False, prepare_comments=False, set_aside_missing_documents=True)
    assert [path.name for path in produced] == [names["markdown/source/kept.md"]]
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("MJPDF_FAILURE")]
    assert lines == [f"MJPDF_FAILURE\t{names['markdown/source/gone.md']}\tdocs-reviews\tdocument_input_unavailable: "
                     "document input unavailable: markdown/source/gone.md"]

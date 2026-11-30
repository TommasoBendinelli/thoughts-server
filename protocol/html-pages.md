<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# A source folder's HTML pages

Status: version 1 (2026-11-09); a Project's default folder has pages too since 2026-11-24. Capability `html_pages_v1`. Server: `src/thoughts_server/html_pages.py`;
writer: `clients/thoughts-cli` (`thoughts_cli/html_pages.py`, `add-html-page`); Mac:
`thoughts-desktop tools/publisher/htmlpages.cpp`.

## 1. Model

An HTML page is one self-contained UTF-8 file of a source folder of a Library Project: a connected
`docs-*` folder or the Project's default folder (`.thoughts/projects/<64 hex>/default`, the folder of
notes made without a docs folder):

```
<folder>/tex/support/html/<name>.html      name: [A-Za-z0-9][A-Za-z0-9_.-]{0,122}\.html
docs-concepts-a6fe5d/tex/support/html/irt.html
.thoughts/projects/c7623d93…d0e0f/default/tex/support/html/prompts.html
```

`<folder>` is always the folder's full docs-root path, so a link names the same page on every device.

A note of that folder links it with `\href{thoughts-html:<path>}{text}` (Markdown
`[text](thoughts-html:<path>)`), and Thoughts opens it in the sandboxed viewer (no network, forms,
frames or storage; `docs/HTML_ATTACHMENTS.md`). Only pages of the note's own folder resolve: a
PDF's source artifact carries the pages of its folder. A page may instead be *live*, a stub naming an
address readers load (`html-live-pages.md`).

- **Bytes** are an object (`POST /v1/objects`, at most 100 MB, UTF-8). They are never a canonical
  source: no merges, no source history.
- **The folder's list** is the HTML attachment manifest `<folder>/tex/support/thoughts_html_attachments.txt`
  (`{"schema_version": 1, "attachments": [{kind: "html_attachment", path, sha256, object, bytes}]}`). It is a
  canonical source, so every device receives it with the folder's other sources. Only the server writes it
  (`POST /v1/html-pages`, and the older Library action `import_html`); clients never publish it.
- **Builds.** Every PDF build of a folder's document materializes the listed pages and records them
  as `html_attachment` source resources, next to the HTML files a Mac uploads with the PDF's build
  inputs. The list wins: a listed page replaces a build input's copy of the same path, so a page
  changed on the server is in the next build even while a Mac still uploads its older copy. A page
  added or changed on the server is therefore in the next build of each of the folder's PDFs, and a
  client opens it from the PDF's source artifact.
- **Rebuilds.** A PDF of the folder is out of date (render state `out_of_sync`, "The folder's HTML
  pages changed after the server's latest build.", selected by the next render check) when the list
  changed after its build, or when its recorded `html_attachment` resources miss a listed page or
  carry another version of one, although no compiler reads the list. A publication without recorded
  resources is not judged by its pages.
- A change of the list never changes a Library Project's revision, so it never makes another
  device's queued Project change stale.

## 2. API

`GET /v1/html-pages[?folder=<folder>]`

```json
{"pages": [{"path": "docs-x/tex/support/html/a.html", "folder": "docs-x", "sha256": "…", "size_bytes": 1234, "title": "Training curves"}],
 "unlisted_pages": [{"path": "…", "folder": "docs-x", "sha256": "…", "size_bytes": 1, "targets": ["x.pdf"]}]}
```

`title` is the text of the page's first `<title>` within its first 256 KiB (entities decoded, white space
collapsed, at most 200 characters), left out when it has none; a reader names the page by it, as the
desktop Library does, and by its file name otherwise. Live pages and snapshots also carry the facts of
protocol/html-live-pages.md 4.

Without `folder`, the pages of every folder (no `unlisted_pages`). With `folder`, also the pages that
only the folder's latest build-input snapshots carry (a Mac that has not listed them yet): they
exist, and a link to them works, but they are not in the list. `422 invalid_folder` for a name that
is neither a `docs-*` folder nor a default folder.

`POST /v1/html-pages`

```json
{"operation_id": "<uuid>", "folder": "docs-x",
 "changes": [{"path": "docs-x/tex/support/html/a.html", "sha256": "<new object or null>", "base_sha256": "<current or null>"}]}
```

1 to 100 changes, applied together in one new revision of the list, or none:

- `sha256` is the page's new object (uploaded first), `null` removes the page. `base_sha256` is the
  page's current object in the list, `null` when the list has none.
- A change whose page already has `sha256` is done and skipped (a retry). Any other `base_sha256`
  mismatch refuses the request: `409 html_page_changed` with `path` and `current_sha256`.
- `422 invalid_folder` (not a source folder of a Library Project), `422 invalid_html_page_path`
  (another path, or a name that differs from a listed one only in case), `409 html_page_object_unavailable`
  (object missing), `422 invalid_html_page` (empty, over 100 MB or not UTF-8), `422 invalid_request`.
- Answer: `{"folder", "changed": [paths], "pages": [the folder's pages]}`.

## 3. Writers

**thoughts-cli `add-html-page`** `{folder, name, html, replace?, request_id}` (the connector's
`add_html_page`): uploads the page and adds it, or with `replace: true` replaces the listed or unlisted
page of that name (`html_page_exists` otherwise). It answers `path`, `link`, a LaTeX and a Markdown
form, and a warning when the page loads resources from the network.

**Link check.** thoughtsctl on the Mac and thoughts-cli refuse a proposal whose replacement adds a
`thoughts-html:` link to a page its note's folder does not have: `invalid_link`, with `links[]` of
`{reason: html_page_not_found | html_page_other_folder, command: "thoughts-html", text, line, message,
suggestion?}`. Links already in the source are not checked.

**Moving a note.** `move_source_document` (a note moved to another Project) lists in the
destination folder every page of the origin folder that the moved files link
(`thoughts-html:docs-<origin>/tex/support/html/<name>.html`), with the same object, and rewrites
those links to `docs-<destination>/...`. The plan shows them as `html_pages` (`source`,
`destination`, `sha256`, `bytes`) and its digest covers which pages move. A default folder's pages move the
same way (`thoughts-html:.thoughts/projects/<id>/default/...`). The origin keeps its pages:
a Mac lists again a page only the server removed (table below). Links to a page the origin has
neither listed nor built stay as they are, with a warning. Capability `library_project_source_folder_v1`.

## 4. The Mac

Each Sync's source steps (the source installer after Fedora's sources moved, and every source
publication) compare, for each folder, the local files `tex/support/html/*.html` (`L`), the folder's
pages on Fedora (`M`, `GET /v1/html-pages`) and the last version both agreed on (`S`, kept per path in
`html-pages.json` next to the publisher's state):

| L | M | S | Action |
|---|---|---|---|
| = M | | | agreed: `S := M` |
| none | some | `= M` | deleted here: remove it on Fedora (only while the folder's `tex/support/html` exists; otherwise install `M`) |
| none | some | other | install `M` |
| some | none | | new or changed here: add it on Fedora (`base null`) |
| some | some | `= L` | changed on Fedora: install `M` |
| some | some | `= M` | changed here: replace it on Fedora (`base M`) |
| some | some | other | both changed: keep `L` in `.thoughts/html-page-conflicts/<UTC time>/<path>`, install `M` |

All of one folder's uploads are one request. `html_page_changed` leaves `S` as it is, so the next Sync
decides again. A server without `html_pages_v1` (404) is skipped. Installing a page is an ordinary
local change of the folder: the Mac's next build inputs carry it too.

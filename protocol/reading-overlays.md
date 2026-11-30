<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Reading overlays

Capability `reading_overlays_v1`. An agent lays a reading guide over a Library PDF: coloured marks
on passages (read carefully, skim, skip, a note) each with an optional comment, so that the user
sees what to read and why. The typical request (Agent Study, 19 Nov 2026): "I want to read this:
highlight, from my mental model, what I should read and what I already know, and comment on it."

An overlay belongs to an agent, not to the user: it is kept apart from the user's own comments,
feedback (document-feedback.md) and review cards, and agents never read it back as the user's
opinion. The user can hide an overlay, delete it, or delete single marks.

Status: server `reading_overlays_v1` (branch feature/reading-overlays, tests/test_reading_overlays.py);
agent tools in the Fedora connector, the Mac plugin and `thoughts-cli` (§3.3). Clients: the Mac reader
(§4) in progress, the phone later.

## 1. Record

- `entity_type`: `"reading_overlay"`, `collection`: `"reading-overlays"`, `entity_id`: the
  overlay's `overlay_id`, a random lowercase UUIDv4 made by the server when an agent adds it.
- Delivered by `/v1/changes` (tombstones included), `/v1/projections` (non-deleted only) and the
  `/v1/document-sync` snapshot of the document `document.document_id`, exactly as document
  feedback (document-feedback.md §1). No render impact: an overlay never triggers a build.
- `/v1/ready` and `/v1/health` list `reading_overlays_v1`. Clients that do not know the entity type
  ignore it.

```json
{
  "schema_version": 1,
  "overlay_id": "5b0c1f6e-2a47-4d1e-9c3b-7e8f2a6d4c10",
  "title": "What to read, from your mental model",
  "summary": "Sections 1-2 repeat what your KL cards cover; read Section 3 and Table 2 closely.",
  "document": {
    "document_id": "c1e62ecc-2dfb-4259-97cc-e319b1186848",
    "pdf_sha256": "f4c8827551095a63ce58c6b1e2c5946014b7b3f62d0f96a780a2931f601a561e",
    "filename": "On-Policy_Distillation_-_Thinking_Machines_Lab_78b3d25ddf95_0ea4d1da.pdf"
  },
  "author": {"agent": "claude", "label": "Agent Study", "conversation_id": "<uuid>",
             "conversation_url": "https://claude.ai/code/session_…"},
  "marks": [
    {
      "mark_id": "m1",
      "kind": "skip",
      "comment": "You know reverse KL from 6 cards (last reviewed 12 Nov).",
      "anchor": {
        "version": 1,
        "quote": {"exact": "Reverse KL has natural synergy with RL", "prefix": "", "suffix": ", which"},
        "pdf": {
          "document_id": "c1e62ecc-2dfb-4259-97cc-e319b1186848",
          "pdf_sha256": "f4c8827551095a63ce58c6b1e2c5946014b7b3f62d0f96a780a2931f601a561e",
          "regions": [{"page": 3, "rect": [0.0830, 0.2010, 0.9120, 0.2150]}]
        }
      }
    }
  ],
  "revision": 1,
  "created_at": "2026-11-19T17:30:00.000Z",
  "updated_at": "2026-11-19T17:30:00.000Z",
  "created_origin_id": "fedora-connector",
  "origin_id": "fedora-connector",
  "deleted": false
}
```

- `title`: 1–120 characters, one line. `summary`: 0–4000 characters, plain text (the agent's
  overall advice, shown above the marks).
- `document`: the document, the exact PDF bytes the current marks were placed on, and the Library
  filename at that time. Every mark's `anchor.pdf` has this `document_id` and `pdf_sha256`. A
  replacement (§3.1 `replace_overlay_id`) placed on a newer PDF version of the document changes
  `pdf_sha256` and `filename`; `document_id` never changes. PDF retention keeps the PDF named by
  `document.pdf_sha256` while the record exists, deleted or not, as for feedback.
- `author`: `agent` (`claude`, `codex`, …: `[a-z][a-z0-9_-]{0,31}`), `label` (0–80 characters, one
  line, the name the user knows the agent by, e.g. the session's name; may be empty), and when known
  `conversation_id` (at most 128 characters, one line) / `conversation_url`
  (`https://claude.ai/code/session_…` or `codex://threads/<uuid>`, as agent notes and proposals
  record them), so the Overlay tab can open the conversation.
- `marks`: 1–500 marks in reading order (a deleted record may have none). Each has
  - `mark_id`: unique in the overlay, 1–16 characters `[A-Za-z0-9_-]`;
  - `kind`: `read` (read this carefully), `skim` (read quickly), `skip` (the user can leave it out,
    usually because they know it) or `note` (no advice, only the comment);
  - `comment`: 0–2000 characters, plain text, the agent's reason or remark (required, at least 1
    visible character, for `note`);
  - `anchor`: document feedback's anchor (RCF §3) with larger limits: `version` 1, `quote.exact` (the
    marked text, 1–20000 characters), `quote.prefix`/`suffix` (the server writes up to 32 characters
    around it; up to 200 are accepted, as for feedback), and `pdf` with `document_id`, `pdf_sha256`
    and 1–400 `regions` (one rectangle per line, `page` 1-based, `rect` `[left, top, right, bottom]`
    normalized to the page's crop box as displayed, its `/Rotate` applied, top-left origin), in
    reading order, possibly across pages.
- `deleted_at` (RFC 3339) may come with `deleted: true` and only with it; the server's DELETE sets it.
  Unlike feedback it is not required, so a client may write the record exactly as above.
- Unknown fields are kept, as for feedback. An invalid record refuses the whole `/v1/operations`
  batch with 422, as for feedback.
- Immutable: `overlay_id`, `document.document_id`, `author`, `created_at`, `created_origin_id`. A
  later write that changes `author`, `created_at` or `created_origin_id` keeps the first values (as
  feedback keeps its anchor); one that names another `document.document_id` is refused (409 for the
  batch). A later revision may change `title`, `summary` and `marks` (and, through the server's
  replacement, `document.pdf_sha256` and `document.filename`).

## 2. Merge (server, normative)

As document feedback (document-feedback.md §3, RCF §5): last revision wins, delete is sticky in
every arrival order. The user's edits are revisions too:

- **Delete a mark**: the client writes revision + 1 with that mark left out of `marks`. A record with
  no marks left is written as `deleted: true` instead (with the last mark kept or `marks: []`).
- **Delete the overlay**: `deleted: true`, revision + 1.
- **An agent replaces an overlay** (§3 `replace_overlay_id`): revision + 1 with the new title,
  summary and marks.

Clients never change `anchor`s (the passage is found again at display time, §4). Writes the server
makes itself (§3) are operations of its device `thoughts-reading-overlays` in `/v1/changes`, with the
whole record as `payload` and `origin_id` the device that asked (e.g. `fedora-connector`); their
`provenance` is `reading-overlay-add:<request_id>`, `reading-overlay-replace:<request_id>` or
`reading-overlay-delete`.

## 3. Agents

### 3.1 `POST /v1/reading-overlays` (any device of the Library, as pdf-locate)

```json
{
  "request_id": "<uuid>",
  "filename": "<Library filename>.pdf",
  "title": "What to read, from your mental model",
  "summary": "…",
  "author": {"agent": "claude", "label": "Agent Study", "conversation_id": "<uuid>"},
  "marks": [
    {"kind": "skip", "quote": "Reverse KL has natural synergy with RL", "page": 3, "comment": "…"},
    {"kind": "read", "from_quote": "3 Method", "to_quote": "as shown in Table 2.", "comment": "…"},
    {"kind": "note", "anchor": "equation.4", "comment": "This is the loss you asked about."}
  ],
  "replace_overlay_id": null
}
```

- `request_id` (a UUID) is required. Exactly one of `filename` (`.pdf` optional) and `document_id`.
  `author.agent` is required; `label`, `conversation_id` and `conversation_url` are optional (as in
  §1). `summary` defaults to `""`. `marks` 1–500; a body of at most 1 MiB. Unknown fields, in the
  body or in a mark, are refused (`invalid_reading_overlay`), so a misspelt field is not ignored.
- Each mark has `kind`, optional `comment` (as in §1) and gives its passage in one of three ways;
  the server places it on the PDF version the Library has now with the text search of
  `POST /v1/pdf-locate` (agent-notes.md, "Links to a place in a PDF": same matching rules and cache):
  - `quote` (1–300 characters, optional 1-based `page` to start the search): the first occurrence
    from that page on, which may run on onto the next page (across its page number or running head,
    see below).
  - `from_quote` and `to_quote` (each 1–300 characters, optional `page` for `from_quote`): from the
    start of the first `from_quote` to the end of the first `to_quote` match that starts at or after
    `from_quote`'s start and ends at or after its end (so `to_quote` equal to `from_quote` marks just
    that text), searched on `from_quote`'s page and at most 20 pages after it; a match may run across
    a page break. This marks whole sections and paragraphs without quoting them.
  - `anchor` (a named place as `\PdfLink` takes it, protocol/pdf-links.md: `equation.4`,
    `section.3`, `page.N`, `document-start`, a doc-anchor name), optionally with `to_quote`: from the
    anchor's line to the end of `to_quote`, as above. Without `to_quote` it marks the anchor's line.
    The anchor's line is the highest line of text on the anchor's page, as displayed, whose middle is
    below the anchor's point (1 pt tolerance) and which ends right of it (so a two-column page takes
    the anchor's column; for `equation.N` it is the display equation, a big operator's limits apart).
    `page` does not go with `anchor`.
- Limits: a placed mark covers at most 400 lines (`regions`) and 20000 characters (`quote.exact`);
  a longer one is `range_too_long` (split it into several marks). The placed record is one operation
  payload, at most 1 MiB as for every record; a larger one is `422 overlay_too_large` and nothing is
  written (fewer or shorter marks, or two overlays). Pages are read with pdf-locate's
  time limit, for the whole request: no new page is read after 20 s, and a mark whose search stopped
  there is `not_found` with a detail that says so (sending again with a new `request_id` searches
  further, since the pages read are kept).
- The server builds each placed mark's `anchor` itself: `quote.exact` is the PDF's text from start
  to end (spaces as the PDF has them, lines and pages joined with a space), `prefix`/`suffix` the
  32 characters before the start and after the end in the text of their pages, `regions` one
  rectangle per line (the union of that line's matched glyph boxes; pieces of one line such as sub-
  and superscripts, inline and display math are one rectangle: pieces that overlap vertically by a
  quarter of the smaller height and are at most a line height apart), normalized as in §1. Where a
  passage runs on across a page break, the page's furniture there is left out of `regions` and
  `quote.exact`: a line in the page's bottom (top) 8 % that is more than 1.5 of its heights apart
  from the text above (below) it, such as a page number or a running head. `mark_id` is `m<k>`,
  `k` the mark's 1-based position in the request (an unplaced mark leaves its number out), and the
  record lists the marks in reading order (page, then position in the page's text).
- **Answer** `201 {"overlay": <record>, "placed": N, "not_placed": [{"index", "field", "code",
  "detail", "closest"?}], "open_url": "thoughts://open/document?document_id=…&overlay=<overlay_id>",
  "replayed": false}`. Marks that cannot be placed (`not_found`, `range_too_long`, `scanned_page`)
  are left out and listed: `index` is the mark's 0-based position in the request, `field` the part
  that failed (`quote`, `from_quote`, `to_quote` or `anchor`), `closest` (for a quote not found) as
  pdf-locate's but with a 1-based `page`. When none is placed the answer is
  `422 {"code": "no_marks_placed", "not_placed": […]}` and nothing is written.
- `request_id` makes the call idempotent for 24 h: the same id with the same body answers the first
  answer again (`200`, `"replayed": true`); with another body `409 request_id_reused`. After 24 h
  the id is forgotten.
- `replace_overlay_id`: an earlier overlay of the same document (not deleted; the server does not
  check which agent made it) is rewritten as revision + 1 instead of adding a new one: new `title`,
  `summary` and `marks`, placed on the PDF the Library has now; `author`, `created_at` and
  `created_origin_id` stay. Unknown is `404 not_found`, another document's overlay
  `422 overlay_document_mismatch`, a deleted one `410 overlay_deleted`.
- Other errors carry `code` and `error_code` (the same value) and `detail`: `404 not_found` (no such
  PDF), `422 invalid_reading_overlay` (the detail names the field, also in `field`, written as
  `marks[3].from_quote` for a mark's), `422 overlay_too_large`, `422 not_a_pdf`, `422 pdf_unreadable`,
  `413 request_too_large` for a body over 1 MiB. `no_marks_placed` carries `error_code` and `detail`
  too.

### 3.2 Listing and removing

- `GET /v1/reading-overlays?filename=|document_id=&include_deleted=false`: the document's overlays,
  newest first (by `created_at`), each with `snapshot` `current` or `earlier` (as feedback's §6) and
  the marks' `page` (first region) and `quote.exact` (cut to 300 characters):
  `200 {"document_id", "filename", "pdf_sha256", "overlays": [{"overlay_id", "title", "summary",
  "author", "document", "snapshot", "revision", "created_at", "updated_at", "deleted", "open_url",
  "marks": [{"mark_id", "kind", "comment", "page", "quote"}]}]}` (`filename` and `pdf_sha256` are
  the document's current ones, null when the Library no longer has it). Not exactly one of
  `filename` and `document_id` is `422 invalid_reading_overlay`; a filename the Library does not
  have, or a document id with neither a Library PDF nor overlays, `404 not_found`.
- `DELETE /v1/reading-overlays/{overlay_id}`: tombstone (revision + 1, `deleted: true`,
  `deleted_at`, `origin_id` the device that asked), `200 {"overlay": <record>, "already_deleted":
  false}`; `404 not_found` if unknown; on a deleted one nothing is written and the answer is the
  record with `"already_deleted": true`.

### 3.3 Agent tools

The Thoughts connector (Fedora), the Mac plugin and `thoughts-cli` offer:

- `add_reading_overlay(pdf, title, marks, summary="", replace_overlay_id=None)`, with `pdf` a Library
  filename (as `import_pdf` and `\PdfLink` name it, `.pdf` optional) or a document id, and marks as
  in §3.1. It answers what the server answers, including `not_placed`, so the agent can fix and
  resend those marks (with `replace_overlay_id`). The tool makes a fresh `request_id` for each call
  and fills `author` itself: `agent`, `label` (the session's name when the tool knows it, or a
  `label` argument) and the conversation (the Mac plugin finds its own; the connector takes a
  `conversation_id` argument, as `send_note` does).
- `reading_overlays(pdf)` and `remove_reading_overlay(overlay_id)`.
- `thoughts-cli`: `add-reading-overlay --pdf <filename> --title <title> [--summary …]
  [--replace <overlay_id>] [--marks <file>|-]` (marks as a JSON array, or `{"marks": […]}`),
  `reading-overlays --pdf <filename> [--include-deleted]` and `remove-reading-overlay <overlay_id>`.

Tool guidance (in the tool descriptions):

- Use when the user asks what to read in a document, or asks for a reading guide. To judge what the
  user knows, call `knowledge_profile` (their review cards) and `mental_model` first, and read the
  document (`read_document`). Say in a `skip` comment what shows they know it (the cards or notes).
- Mark sections and paragraphs with `from_quote`/`to_quote`, not sentence by sentence; quote text
  exactly as the PDF has it (short, distinctive, from one line when possible).
- Leave unmarked what needs no advice. Prefer one overlay per request; to revise it, replace it.
- Afterwards tell the user in your reply or note, with the `open_url`.

## 4. Showing (clients)

- **Overlay tab** in the reader's sidebar, after Cards: the open document's overlays, newest first
  (those of earlier PDF versions too). Each shows title, agent label, date, an eye to show or hide it
  on the page (kept per device; a new overlay is shown) and a menu with Open Conversation (when a
  `conversation_url` is known) and Delete Overlay. Below: the summary, then the marks in page
  order: the kind's colour, the first 100 characters of the quote, the comment. Clicking a mark
  scrolls to it and flashes it. Marks not found in this version are listed last under "Not in this
  version". The tab's title shows the number of shown overlays when it is not 0.
- **On the page**, under the user's own markup: a translucent wash over each region, `read` green
  (52, 168, 83, alpha 0.20), `skim` yellow (251, 188, 5, 0.22), `skip` grey (110, 110, 110, 0.22),
  `note` no wash but a blue underline (66, 133, 244). A mark with a comment has a small comment
  marker in the page margin beside its first region; hovering it shows the comment, clicking opens a
  popup with the comment, the agent's label and Delete Mark. Hovering a wash shows the comment too.
- **Visible markup** gets "Reading overlays" (default on); off hides every overlay. Opening the
  Overlay tab, a mark or an `overlay=` link turns it on, as opening feedback turns the Feedback markup on.
- **Finding the marks** on the PDF on screen: as document-feedback.md §4: the same `pdf_sha256` draws
  `regions` as they are; otherwise the quote is searched near the anchor's pages, a hit is drawn
  where found, no hit is "Not in this version". The result is never written back.
- **Asking about a mark** (since 20 Nov 2026; replaces the popup's OK, Show in Overlay and Delete Mark):
  only a mark's comment marker opens its popup; a tap or click on the wash itself does nothing (the
  Mac still shows the comment on hover). The popup shows the kind, the comment, the start of the quote
  and the byline (agent label · overlay title; tapping it shows the mark in the Overlay tab), an
  optional question field and **Ask About This**; it closes by tapping outside. Delete Mark is in the
  Overlay tab: long-press a mark's row (phone), right-click it (Mac). Ask About This sends a page
  (agent-notes.md, "Pages sent to one session") to the session that made the overlay:
  - the mark's page, rendered as Send Page renders it, with each region of the mark on that page
    washed in its kind's colour (alpha 0.35) and outlined (2 px, opaque), so the passage is plain;
  - `title`: `About “<the quote's first 60 characters>…” (p. <page>)` (no `…` when the quote is shorter);
  - `message` (English, for the agent):
    ```
    Question about a mark of your reading overlay "<overlay title>" on "<document name>", page <page>.
    Mark (<kind: read, skim, skip or note>): "<the quote, at most 300 characters>"
    Your comment: <the mark's comment, or "(none)">
    My question: <the user's question, or "Tell me more about this passage.">
    Answer with a note (send_note) attached to this document.
    ```
  - `document_id`, `document_filename` and `origin` as Send Page sets them (`kind` `phone_page`, `page`,
    `pages`, `document_name`), plus `origin.conversation_id` = the overlay's `author.conversation_id`
    (left out when the overlay has none: then any agent answers, as for any page) and
    `origin.reading_overlay` = `{"overlay_id", "mark_id", "kind"}`;
  - after Send: the same confirmation and answer listening as Send Page.
- **Mark notes** (capability `reading_overlay_mark_notes_v1`, since 20 Nov 2026): a mark may carry
  `note_id`, the lowercase UUID of an agent note (agent-notes.md) with `origin.kind` `overlay_mark` that
  explains the mark at length (formulas rendered, a picture). `comment` stays the short text the
  Overlay tab lists, hover shows, and the popup falls back to.
  - Agents' tools: `add_reading_overlay` takes per mark an optional `note` (Markdown with `$…$` math, or
    HTML, as `send_note` takes). Before the overlay request the tool renders each such note as
    `send_note` renders notes and sends it as an agent note: `title` "<overlay title> · <Read
    carefully | Skim | You can skip this | Note>: “<the quote's first 40 characters>…”", the overlay's
    `document_id`, `origin` `{"kind": "overlay_mark", "conversation_id": <the tool's session>, "agent",
    "reading_overlay": {"request_id", "mark_index": <0-based index in marks>}}`; then it sends the mark
    with that `note_id`. A note that cannot be rendered or sent leaves its mark without `note_id` and is
    reported as a warning; the overlay is still made.
  - The server leaves mark notes out of every inbox, of `GET /v1/agent-notes` and of push; `GET
    /v1/agent-notes/{id}`, its image, receipts and replies work as for any note, and a reply goes to
    the session that sent it (`origin.conversation_id`), the overlay's.
  - Readers: the popup shows the note's image fitted to the popup's width (scrolling when taller than
    about 60% of the screen) in place of the comment's text; a tap or click on it opens the note (the
    note screen on the phone, the Agent Notes window on the Mac), to zoom, mark up and reply. Until
    the note is fetched, or when it cannot be, the comment's text shows.
  - Clients keep `note_id`, and any mark field they do not know, when they write a revision (Delete
    Mark): the server replaces `marks` with what the client sends.
- `thoughts://open/document?…&overlay=<overlay_id>` opens the document with the Overlay tab on that
  overlay, shown. An agent note may carry it as a link (agent-notes.md, "Links to a reading overlay",
  capability `agent_note_overlay_links_v1`).
- Clients show `reading_overlay` records as soon as they sync them; Delete Overlay and Delete Mark
  are queued like feedback writes until the server advertises the capability.

## 5. Conformance tests (server)

`tests/test_reading_overlays.py`, on a pdflatex fixture (tests/fixtures/reading-overlays/guide.tex):
the capability; marks placed by quote, range and anchor cover exactly the glyphs of their text
(pdfplumber, RCF §4.1's glyph-centre rule), one non-overlapping rectangle per line; a range and a
quote across a page break, without the page number; anchors (`section.N`, `equation.1`, `page.N`,
`document-start`) with and without `to_quote`; `not_placed` (`not_found` with `closest`,
`range_too_long`, `scanned_page`) and `no_marks_placed`; crop box and `/Rotate` normalization;
request checks; idempotency and its 24 h; replacement (revision + 1, a newer PDF, mismatch, deleted,
unknown); listing and DELETE; `/v1/changes`, `/v1/projections`, `/v1/document-sync`; client
revisions (delete a mark, sticky delete, Undo, immutable fields, another document refused); invalid
records; PDF retention; migration 0037.

## 6. Not in scope (v1)

Overlays on HTML pages, the web app, the user replying to a mark, agents reading the user's hide or
delete choices back as feedback.

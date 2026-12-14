<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Agent proposals in clients without sources

Capability `web_proposal_decisions_v1`. A client that has no copy of a document's sources (Thoughts Web,
web-app.md "Agent proposals") lists the pending agent edit proposals (agent-proposals.md) of a Library PDF
and accepts or rejects them. The server makes the change, the same way it makes a phone decision
(agent-proposals.md 10.1 and 10.4.1): the wrapper is replaced as in section 7, and the decision record
(`accepted`, `rejected`) is what the Mac's local Accept and Reject record. So the Mac and phone see the
decision and never apply it again. A server without the capability answers `404` to these routes; a
client then shows no proposals.

## 1. Rules

- The server reads proposals from the document's **current canonical sources**, not from its last build:
  the LaTeX and Markdown sources the published PDF's source artifact names (its build segments' inputs and
  its `sources`). A source the server cannot read is left out.
- A decision names the exact version of each source the list was read from and the exact bytes of each
  wrapper. If anything changed since then (an edit on another device, an agent revising a proposal, another
  decision), the server refuses it (`source_changed`) and writes nothing. It never decides on text the
  person has not seen.
- Decisions are online only: a client does not queue them for later.

## 2. Listing

All routes need a device token (`Authorization: Bearer`).

### 2.1 `GET /v1/agent-proposals/summary`

```json
{"documents": [{"filename": "example-paper.pdf", "pending": 4}]}
```

Every Library PDF with at least one pending proposal, sorted by filename. A proposal in a source two PDFs
are built from counts for both. Clients use it for badges; it is cheap (the server keeps counts per source
version).

### 2.2 `GET /v1/agent-proposals?filename=<pdf>`

`filename` is a Library PDF (`^[^/\\]+\.pdf$`). An unknown PDF is `404` with
`{"detail": "...", "error_code": "document_not_found"}`. Otherwise:

```json
{
  "filename": "example-paper.pdf",
  "pdf_sha256": "<the published PDF>",
  "sources": [{"path": "docs-molmo/tex/source/note.tex", "sha256": "...", "revision": 4,
               "format": "tex", "pending": 3}],
  "proposals": [{
    "id": "agent-2222…",
    "source_file": "docs-molmo/tex/source/note.tex",
    "source_sha256": "<the source version this list was read from>",
    "wrapper_sha256": "<SHA-256 of the wrapper's exact UTF-8 bytes>",
    "line": 7,
    "created_at": "2026-12-14T08:41:05.123Z",
    "conversation_id": "3f2b8c1d-…",
    "conversation_url": "https://claude.ai/code/session_…",
    "conversation": {"title": "Example paper note", "session_name": "study-12", "agent": "claude",
                     "device_name": "Mac"},
    "explanation": "Give the dataset size instead of a vague word.",
    "explanation_text": "Give the dataset size instead of a vague word.",
    "original": "The training data comes from many robots.\n",
    "replacement": "The training data comes from 18 robot embodiments and 2.4M episodes.\n",
    "words": [{"op": "same", "text": "The training data comes from "},
              {"op": "removed", "text": "many robots"},
              {"op": "added", "text": "18 robot embodiments and 2.4M episodes"},
              {"op": "same", "text": ".\n"}],
    "places": {"pdf_sha256": "...", "pages": [{"page": 1, "rects": [[0.08, 0.41, 0.62, 0.43]]}]},
    "move": {"half": "paste", "partner_id": "agent-….cut", "partner_source": "docs-molmo/tex/source/a.tex"}
  }],
  "issues": [{"code": "invalid_metadata", "id": "legacy-proposal", "source_file": "…/results.tex", "line": 5}]
}
```

- `sources`: the document's authored sources in its artifact's order, each with its pending count.
- `proposals`: the valid pending proposals (agent-proposals.md 3), in source order. `line` (1-based) is
  where the wrapper starts. `explanation` is as written; `explanation_text` has TeX's escaped characters
  (agent-proposals.md 3.4) as plain characters, for display.
- `conversation_url` is present only when it is a valid URL (agent-proposals.md 3.6). `conversation` is
  present when an `agent_conversation` record (agent-conversations.md) has the proposal's
  `conversation_id`: its `title`, `session_name`, `agent` and `device_name`, each only when set.
- `words`: the changed words, using the tokens and matching of the server's word view (Review's
  changed-word highlight: a TeX command, an escaped character, a run of letters and digits, or one other
  character; `difflib` matching without autojunk). Concatenating `same` and `added` gives the replacement
  exactly. `same` text is the replacement's, so `same` and `removed` give the original up to whitespace;
  a deleted run keeps its trailing space (`"a b c"` to `"a c"`: `a `, removed `b `, `c`). When original and replacement together have
  more than 6000 tokens, or one side is empty, the list is the whole original `removed` and then the whole
  replacement `added`.
- `places`: where the published PDF shows the proposal's text (its changed words when the build marked
  them, else all of it), as page-fraction rectangles `[x0, y0, x1, y1]` with the origin at the top left,
  at most 400. It is present only while the PDF shows exactly this replacement (the SHA-256 of the
  replacement equals the build's `after.sha256` for the proposal) and only for `pdf_sha256`: a client
  draws it only over that PDF.
- `move`: for a move half (agent-proposals.md 12), which half it is and where its partner is pending.
  The two halves are always decided together (3.3).
- `issues`: wrappers that cannot be decided here (invalid markup, duplicate IDs, the codes of
  agent-proposals.md 3), with their file and line, so the client can say to fix them on the Mac.

## 3. Deciding: `POST /v1/agent-proposal-decisions`

```json
{
  "operation_id": "<UUID>",
  "device_sequence": 42,
  "filename": "example-paper.pdf",
  "action": "accept",
  "proposals": [{"id": "agent-2222…", "source_file": "docs-molmo/tex/source/note.tex",
                 "source_sha256": "…", "wrapper_sha256": "…"}]
}
```

`action` is `accept` or `reject`. `proposals` has 1 to 500 different IDs, each with the `source_file`,
`source_sha256` and `wrapper_sha256` the list showed; Accept all and Reject all send every proposal in the
list. `device_sequence` is the device's next sequence (`GET /v1/device-sequence`); operations and
decisions share it.

### 3.1 Checks (before anything is written)

1. The PDF is in the Library (`404 document_not_found`).
2. Every named source is one of its authored sources (`409 not_in_document`).
3. Every named source's canonical version is `source_sha256`, and each source is named in one version
   only (`409 source_changed`).
4. Each named wrapper is still pending in it with exactly `wrapper_sha256` (`409 source_changed`; a
   wrapper whose markup became invalid is `409` with its code from agent-proposals.md 3 and a
   `proposal_id`).

### 3.2 What the server does

The request is stored as an immutable object (`application/vnd.thoughts.web-proposal-decision+json`, key
order `kind`, `schema_version`, `filename`, `action`, `proposals`) and becomes a server-applied resolution
job (`AgentProposalResolution`, agent-proposals.md 10.4.1) with action `accept` or `disregard`
(`reject`), its `proposal_ids`, and the object's SHA-256 as `bundle_id`. The server runs the job before it
answers. The worker checks again that each source and wrapper is exactly as named (a change while the job
waited fails it with `source_changed`), adds the partner of every move half (agent-proposals.md 12, wherever
it is pending), rewrites each source with section 7 (`transform_proposals`), and publishes the change with
`publication_id = job.id`. The reconciler then records `accepted` or `rejected` for those proposals, as for
a phone decision.

The answer (`200`) is the resolution record of `/v1/agent-proposal-resolutions` (`AgentProposalResolutionRecord`):
`status: "applied"`, `action` (`accept` or `disregard`), `proposal_ids`, and `result`, whose
`render_impact` says what happens to the PDF:

- `anchor_only`: an accept that only drops markup. The published PDF already shows the replacement;
  the server rebuilds it without the markup a little later, and its text does not change.
- `pdf`: the PDF text changes (a reject, or an accept of a source whose PDF did not show the replacement).
  The rebuild is queued (`pdf_update`), and the new PDF is published as usual. A client sees it as a new
  `sha256` for the PDF in `/v2/library`.

### 3.3 Retries

A retry with the same `operation_id` and the same request returns the same record (it does not decide
again). The same `operation_id` with any other request is `409 request_conflict`. A `device_sequence`
already used by this device is `409` with `error_code: device_sequence_assigned` and
`next_device_sequence`, as for operations. Nothing was stored, so the client sends the same request
again with that sequence (it may keep the `operation_id`).

## 4. Refusals

Each refusal is `{"detail": "...", "error_code": "<code>"}`; nothing is written.

| status | `error_code` | meaning | client |
|---|---|---|---|
| 404 | `document_not_found` | the PDF is not in the Library | go back to the Library |
| 409 | `source_changed` | a named source or wrapper is no longer as listed | say so, load the list again |
| 409 | `not_in_document` | a named source is not a source of this PDF | load the list again |
| 409 | `request_conflict` | the operation ID was used for another request | new operation ID |
| 409 | `device_sequence_assigned` | the device sequence is taken (`next_device_sequence`) | send again |
| 409 | `move_incomplete`, `move_ambiguous` | a move half's partner is not pending in exactly one place (agent-proposals.md 12) | say it cannot be decided here |
| 409 | a code of agent-proposals.md 3 (with `proposal_id`) | the wrapper's markup became invalid | load the list again |
| 409 | `decision_failed` | the worker could not apply it | show `detail` |
| 503 | — | the server could not write the source now | try again later |

## 5. Undo

`POST /v1/agent-proposal-resolutions/{operation_id}/undo` (agent-proposals.md 10.4.1) undoes a decision
made here like a phone decision: the wrappers come back and the proposals are `pending` again. The undo
is refused (`409`) when the source changed after the decision.

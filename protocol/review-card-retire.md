<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Retiring review cards

The user retires a review card when it should never be offered for review again but its history must stay.
Delete is permanent: the card, its history and its feedback disappear from every view and its source markers are removed.
Retire is reversible: "Restore to review" makes the card active again with its old schedule.

Status: server `review_card_retire_v1` (branch feature/retire-card). Desktop and Android implement §4–§7.
Server `review_card_auto_retire_v1` (branch feature/auto-retire-removed-passages) also retires a card whose passage was removed and restores it when the passage is back (§9).
Conformance cases: `fixtures/review-card-retire.json`. Clients keep a copy and test their fold against it.

## 1. Transport

Retire, restore and their undo are `review_event` records (collection `events`), like answers and skips.
They are queue actions: the event carries `queue_action` and no `rating`.
Review events are immutable on the server (the first write of an `event_id` wins, later writes are `superseded`).
No new endpoint, record type or migration is needed.

Clients may upload these events to any server version.
A server without `review_card_retire_v1` stores and serves them unchanged, because review events are free-form and queue actions are never ratings (`review_reanchor._deleted_review_card_ids` ignores them).
The capability says that the server validates them (§3) and knows retired cards (§6).

## 2. Events

All three share `schema_version: 3`, a random lowercase UUIDv4 `event_id` (equal to the operation's `entity_id`), `card_id` (lowercase UUID), `reviewed_at` (UTC ISO 8601, the moment of the action on the device) and `origin_id` (the device).
A `review_version` stamp (protocol/README.md) may be added as for any feedback record.

- Retire: `"queue_action": "retire"`.
- Restore to review: `"queue_action": "restore"`.
- Undo of a retire or a restore: `"queue_action": "undo_retire"` and `"undone_event_id": "<event_id of that retire or restore>"`.

Example:

```json
{"schema_version": 3, "event_id": "6f1c…", "card_id": "79cf49c9-…", "queue_action": "retire",
 "reviewed_at": "2026-10-27T14:02:11.204Z", "origin_id": "android-…"}
```

The events carry no `rating`, `review_tags`, `skip_id`, `skip_until`, `interval_action` or `retracted_event_id`.
Older clients therefore never read them as answers, skips or retractions (§8).

## 3. Server validation

With `review_card_retire_v1` the server refuses an operation batch (HTTP 409, nothing stored) containing a review event whose `queue_action` is `retire`, `restore` or `undo_retire` when:

- `schema_version` is not 3, or `card_id` is not a UUID, or `reviewed_at` is not an ISO 8601 time;
- it also carries `rating`, `retracted_event_id` or `interval_action`;
- an `undo_retire` lacks a UUID `undone_event_id`.

The server does not check that the card exists, is approved or is not deleted, and it does not check the target of an undo: events may arrive in any order (§4).

## 4. Fold: the retired state of a card

The state is a pure function of the set of the card's review events, so arrival order does not matter.

1. Deletion wins. A card with a deliberate delete event (`rating: "delete"` that is not an inferred source deletion, as `_deleted_review_card_ids` defines it) is deleted, whatever its retire events say and in whichever order they arrived.
2. Valid actions: events of the card with `queue_action` `retire` or `restore`, a parseable `reviewed_at`, and `card_id` equal to the card.
3. Undo: an `undo_retire` event cancels the action whose `event_id` is its `undone_event_id`, if that action belongs to the same card. An undo that names an answer, a skip, another card's event or an unknown event does nothing. An undo that arrives before its target cancels the target when it arrives.
4. The card is retired when the latest valid action that is not cancelled, ordered by `reviewed_at` and then by `event_id` (the order of review history), is a `retire`. Otherwise it is active.
5. `retired_at` is the `reviewed_at` of that retire event, and `retire_event_id` its `event_id`.

This is last-writer-wins by action time, the same order the clients use to fold answers.
Retiring an already retired card or restoring an active one is allowed and harmless.
A retired card that is deleted later is deleted; there is no way back from deletion, as today.

## 5. What retirement changes

Retire and restore never change the schedule.
The answer fold ignores queue actions, so the card keeps its interval, due date, review and lapse counts.
After a restore, a due date in the past simply makes the card due now.

A retired card:

- is not offered for review: excluded from library-wide and per-document review sessions, the next-card choice, due and overdue counts, "Skip all due" targets and Today summaries;
- is not counted as an active card in the Library review-card columns (clients count only active cards; deleted cards were already excluded);
- keeps its review history, tags, group notes and answer note, its answer feedback, its source markers and answer location;
- is pinned to the PDF version it was on when it was retired: the server no longer re-anchors it, links it to source or projects new publications onto it, so its `primary` (`pdf_sha256`, page, regions, `source_anchor` segments) stays as it was. Clients list and draw it only on that version (an earlier version opened from History), not on the current PDF, and show no placement problem for it;
- comes back through the usual placement when it is restored: the server places a card that a `restore` (or an `undo_retire` of its retire) makes active again on its document's current publication, as a build places its cards;
- is shown in History and the card's details with the state "Retired <date>", and in the card browser under the state/filter Retired;
- can be answered from an older client that does not know retirement (§8). Such an answer is recorded as usual and does not restore the card.

## 6. Server

The server keeps no state table for retirement: it reads the events.
`review_retirement.retired_review_cards(events)` implements §4 and `retired_review_card_ids(session)` reads it from the stored events.
Re-anchoring, source linking and the projection of a publication's review anchors skip them, like deleted cards (`review_reanchor._frozen_review_card_ids`); `operations.apply_batch` places a card again on the current publication when a restore or undo makes it active (`review_reanchor.place_restored_cards`).
Document deletion writes its usual delete events for retired cards too.
With `review_card_auto_retire_v1` the same projection retires and restores cards by itself (§9, `review_passage_check.py`).

## 7. Clients

- Review card menu (⋮): "Retire card" directly above "Delete card". It writes a retire event and takes the card out of the current session like Delete. The session's Undo writes `undo_retire` for that event and brings the card back.
- Wherever a retired card is shown (card details, card browser, History panel): "Restore to review" instead of "Retire card". Restore writes a restore event.
- Delete's confirmation also says that Retire keeps the history.
- History lists the events as "Retired", "Restored to review" and "Undo retire" with their time.
- Agent tools (MCP `search_review_cards`, `knowledge_profile`, the claude.ai connector) report retired cards with status `retired` and `retired_at`. Deleted cards stay excluded. `knowledge_profile` keeps using a retired card's history.

## 8. Older clients

An older client ignores the three events when it folds answers and skips:
Android before feature/retire-card reads an unknown `queue_action` as neither answer nor skip, and the desktop's `foldEvents` and skip fold skip every `queue_action` event.
Nothing is lost: an older client keeps the events and uploads nothing in their place.
What it shows: the card stays active and due there, and can be reviewed there.
Its History lists a retire or restore as a plain "Review" entry on Android and does not list it on the desktop.
Once updated, the client shows the card as retired again, because the state comes from the events.

## 9. Retired and restored by Thoughts

With `review_card_auto_retire_v1` the server retires a card by itself when the whole passage of the card was removed from its note.
It restores the card when the passage is back.
It writes ordinary retire and restore events (§2), so the fold (§4), §5 and older clients (§8) do not change.

### 9.1 Retire

When a new PDF of a document is published, the server retires a card of that document when all of these hold:

- the card is active and has source markers (`primary.source_anchor.version` 2). PDF-only cards are never retired this way;
- the new PDF has none of the card's segments, and the card does not follow its markers to another document. A card that lost only some of its segments is not retired: it needs attention, as before;
- the card had its passage: the PDF before placed it, or, for a card that was never retired or restored, the server stored a version of its note with the card's markers;
- the card's id is in no current source file of the Library. A removal still pending as an agent proposal, or a passage moved to another note, therefore retires nothing.

The card's record keeps its placement problem (`reanchor.state` `needs_attention`). A retired card shows none (§5).

### 9.2 Restore

The server restores a card whose retire (§4) is one of its own retire events when its passage is back.
The check runs when a PDF of the card's document, or of a document that lists the card's markers, is published.
The passage is back when the card's id is in the current text of a source that PDF compiled, of the card's own note, or of a file holding its markers.
The same publication places the card again (§5).

A card the user retired is never restored by Thoughts.

### 9.3 The user decides last

A card the user restores, or whose retire the user undoes, while its passage is still gone stays active.
It needs attention, and no later publication retires it again for the same removal.
Only a removal after a publication placed the card again counts.
The same holds for a card the user retired, whose passage was removed meanwhile, and that the user restored.

### 9.4 Events

Both events come from the system device `thoughts-passage-check`, which is their `origin_id`.
Their `event_id` is a UUID version 5 derived from the card, the publication and the card's previous retire, restore or undo event, so a publication placed again writes nothing twice.
Their `reviewed_at` is the server's time, in milliseconds, later than the card's previous retire, restore or undo event.

```json
{"schema_version": 3, "event_id": "…", "card_id": "79cf49c9-…", "queue_action": "retire",
 "reviewed_at": "2026-11-23T14:02:11.204Z", "origin_id": "thoughts-passage-check",
 "reason": "passage_removed",
 "passage_removed": {"source_files": ["docs-paper/tex/source/main.tex"], "pdf": "paper.pdf"}}
```

```json
{"schema_version": 3, "event_id": "…", "card_id": "79cf49c9-…", "queue_action": "restore",
 "reviewed_at": "2026-11-24T09:30:00.512Z", "origin_id": "thoughts-passage-check",
 "reason": "passage_returned",
 "passage_returned": {"source_files": ["docs-paper/tex/source/main.tex"], "pdf": "paper.pdf"}}
```

- `passage_removed.source_files`: the files of the card's segments, its note. `pdf`: the PDF published without the passage.
- `passage_removed.not_compiled` (optional, `true`): the markers are still in the card's own note, but the build compiled none of its files (the paper no longer inputs it, e.g. an appendix left out of a short version). Such a card is restored only by a build that compiles a file holding its id. Clients show it like any other automatic retire.
- `passage_returned.source_files`: the files that hold the card's id again. `pdf`: the PDF whose publication restored the card.

A client recognizes them by `origin_id` `thoughts-passage-check` and `reason`.
They are retire and restore events like the user's: Restore and the session's Undo work on them as on any other.

### 9.5 Clients

Clients may show:

- a notice when Thoughts retired a card: the card's question, "Retired by Thoughts: its passage was removed from <note>" with the note's title or file name from `passage_removed.source_files`, and a Restore button that writes the user's restore event (§2, §9.3);
- in History and the card's details: "Retired by Thoughts: its passage was removed from the note" and "Restored by Thoughts: its passage is back", in place of "Retired" and "Restored to review";
- in the card browser: the card under Retired, like any retired card.

A client without §9 shows these events as a retire and a restore. Nothing else changes.

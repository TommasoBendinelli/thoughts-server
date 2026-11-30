<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Review drafts: the before step, live on every device

Capability `review_drafts_v1`. While a review card is being answered, its **before step** (the
sliders asked before the answer is shown, e.g. Confidence · Feeling · Setup, and the before note) is
shared between the user's devices as it is filled in: a pick on the phone shows on the Mac within a
second or two, and the other way round, with no Sync. User request, 22 Nov 2026: "When I click it,
it syncs automatically on all devices. I don't need to pull Sync for this."

Status: server branch `feature/review-drafts` (tests/test_review_drafts.py); clients: the Mac review
(shell/reviewoverview.cpp) and the phone review (ReviewSessionController.kt).

A draft is not part of the Library: it is never in `/v1/changes`, `/v1/projections`, a snapshot or a
build, and it is never read by agents. It lives until the card's answer is recorded (then the
answer, uploaded by Sync as before, carries the before step as `review_phases`) or until it is
cleared. Only the before step's content is shared: when the answer was shown (`answer_shown_at`),
whether the step was reopened, the after step (tags, interval, notes) and the masks stay on the
device where they happen.

## 1. Record

One draft per review card and Library:

```json
{
  "card_id": "6f1c2d3e-0000-4000-8000-000000000001",
  "before_tags": ["Unsure", "OK", "Glasses"],
  "before_note": "So I think I know, I mean, I have like a rough idea of the high-level stuff",
  "based_on_answer_at": "2026-10-04T08:12:00Z",
  "revision": 3,
  "sequence": 1042,
  "updated_at": "2026-11-22T19:12:03.512Z",
  "from_this_device": false
}
```

- `card_id`: the review card's ID as the clients store it, compared case-insensitively and stored
  lowercase; 1 to 128 characters of `[A-Za-z0-9-]`. The server does not check that the card exists.
- `before_tags`: the tags picked in the before step, in pick order, as stored in answers (tag
  names, not display labels; a merged tag's final name); 0 to 64 distinct strings of 1 to 200
  characters. Clients keep only the tags that are steps of the groups asked before.
- `before_note`: the before note as typed, `""` for none; at most 20,000 characters.
- `based_on_answer_at`: the card's last recorded answer (its event time, RFC 3339 UTC) when the
  before step began, as the writing device knew it; `null` when the card had never been answered.
  It tells a stale draft from a current one (§4.3).
- `revision`: starts at 1, +1 on each write of this card's draft (a delete and a later write go on
  counting).
- `sequence`: a Library-wide number, higher for every change of any draft (writes and deletes); the
  cursor of §2.4.
- `updated_at`: the server's time of the change (RFC 3339 UTC, milliseconds).
- `from_this_device`: true when the caller's device made this change (the echo of its own write).

A deleted draft is a tombstone: `{"card_id", "deleted": true, "reason": "answered" | "cleared",
"revision", "sequence", "updated_at", "from_this_device"}`.

## 2. Endpoints (`Authorization: Bearer <device token>`, JSON)

Errors are `{"detail": "...", "error_code": "..."}`: `invalid_review_draft` (`422`: not JSON, a field
of the wrong type or out of its limits, an invalid `card_id`), `review_draft_too_large` (`413`: a body
above 128 KiB), `review_draft_not_found` (`404`).

1. `PUT /v1/review-drafts/{card_id}` — body `{"before_tags": [...], "before_note": "...",
   "based_on_answer_at": "..." | null}`. Stores the draft (the last write wins; there is no base
   revision) and answers `200` with the record of §1. A body with no tags and an empty (or blank)
   note is a delete with reason `"cleared"` and answers the tombstone. Writing the same content
   again changes nothing (same revision and sequence, `200`). Unknown fields are ignored.
2. `DELETE /v1/review-drafts/{card_id}` — optional body `{"reason": "answered" | "cleared"}`
   (default `"cleared"`). `200` with the tombstone, also when there was no draft (then it is
   recorded all the same, so the other devices hear of it), except that deleting a tombstone again
   changes nothing, unless it is `"answered"` after `"cleared"` (a before step emptied, then the card
   answered): that is a change, so the other devices still Sync for the answer.
3. `GET /v1/review-drafts/{card_id}` — `200` with the draft, `404 review_draft_not_found` when there is
   none or it is deleted.
4. `GET /v1/review-drafts/changes?after=<sequence>&wait=<seconds>` — the changes with a `sequence`
   above `after`, oldest first, at most 200: `{"changes": [record or tombstone], "cursor": <the
   highest sequence returned, or after when none>, "more": true | false}`. Without `after` (or
   `after=0`): every current draft, no tombstones, and `cursor` the highest sequence of the Library.
   `wait` (0 to 25, default 0): when there is nothing after `after`, the request waits up to that
   long for a change and answers as soon as one is committed (any device, any process), else
   `{"changes": [], "cursor": after, "more": false}`. An `after` above the highest sequence (a
   server restored from an older copy) answers every current draft and the real cursor, as without
   `after`. `400 invalid_review_draft` for a non-integer `after` or `wait`.

`/v1/health` and `/v1/ready` list `review_drafts_v1`.

## 3. Server rules

- Tombstones are kept 30 days, drafts not written for 30 days are deleted (as tombstones with
  reason `"cleared"`, also kept 30 days); a client whose cursor is older reads the current drafts
  again (it starts without `after`) when the server answers a cursor that went backwards. Clients
  never depend on a tombstone older than a day.
- No push to the phones: clients ask while a review is open (§4).
- A write never needs a build, a Project revision or an object.

## 4. Clients

Only when the server lists `review_drafts_v1`. Nothing here blocks the review: every request runs in
the background, failures are logged and retried at the next change or poll, and offline the review
works as before with the device's own kept before step.

### 4.1 Writing

- After each before-step pick (or a pick cleared), `PUT` the whole draft at once. After an edit of
  the before note, `PUT` 600 ms after the last keystroke (and at once when the note loses focus,
  Reveal or Next).
- When the card's answer is recorded (Next), `DELETE` with reason `"answered"`. When the before step
  is emptied (no picks, no note), the `PUT` of §2.1 deletes it.
- One request per card at a time; a change made while one is in flight is sent after it with the
  newest content.

### 4.2 Reading

- When a card is shown with a before step, `GET` its draft. A draft with picks or a note that the
  device does not have yet replaces the device's own before step for the card (picks and note), when
  the device has not changed that step since its last write (or never wrote it); otherwise the
  device's own newer step stays and is written (`PUT`).
- While a review is open (a card shown), keep one changes request open (`wait=25`), and restart it
  when it answers. A change of the card shown, not `from_this_device`, is applied at once: the
  sliders move to the picked steps, the note text is replaced (not while the user is typing in the
  before note with an edit not yet written: then it is applied when the edit is written, and the
  last write wins), and the before summary line shows them. Changes of other cards update the
  device's kept before step of those cards (ReviewBeforeDrafts / beforeStepsPath), so a card shown
  later starts from them.
- A tombstone with reason `"answered"` of the card shown, not `from_this_device`: the device forgets
  its before step for the card and starts a Sync (about 10 s later, so the answer the other device
  records reaches the server first); the Sync brings the answer and the review moves on. Reason
  `"cleared"`: the device clears the card's before step.

### 4.3 Stale drafts

A draft whose `based_on_answer_at` is earlier than the card's last answer as the device knows it
belongs to an answer already given: the device ignores it and deletes it (`DELETE`, `"cleared"`). A
draft based on a later answer than the device knows (another device recorded one the device has not
synced yet) is current: it is applied.

## 5. Conformance

1. A `PUT` then `GET` returns the same tags, note and `based_on_answer_at`; `revision` 1, then 2 after
   another content, unchanged after the same content.
2. A changes request waiting on `after=<cursor>` answers within a second of another device's `PUT`,
   with that draft and `from_this_device: false`; the writer's own poll shows it with `true`.
3. `DELETE` with `"answered"` answers a tombstone that the changes feed delivers after the cursor.
4. An empty `PUT` deletes (tombstone `"cleared"`); a `GET` then answers `404`.
5. Without `after`, the changes request lists current drafts only, no tombstones.
6. Limits: 65 tags, a 201-character tag, duplicate tags, a 20,001-character note, a bad `card_id` or
   a non-string tag are `422 invalid_review_draft`; a body above 128 KiB is `413`.
7. Drafts belong to their Library: another Library's device never sees them.

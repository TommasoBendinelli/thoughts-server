// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Document feedback records as the apps edit them (protocol/document-feedback.md), with no DOM, so
// tests run them in Node. Every change of a record is an update: revision + 1, a later `updated_at`,
// this origin, every other field kept (§3, §14), as the Mac's DocumentFeedback / ReviewCardFeedback
// write them. Only Change passage makes a new record, because an anchor never changes: the new one
// and the old one's tombstone (§14 "Change passage carries the star to the new record").

export const MAX_COMMENT = 4000;
export const MAX_PICTURES = 8;
// A picture is made at most this many pixels on its longer side before it is uploaded (§12).
export const PICTURE_SIDE = 2048;

const SHA256 = /^[0-9a-f]{64}$/;

/** What the user sees a record as: "like", "dislike", "question", "other" (a comment), "drawing", "text", or null. */
export function choiceOf(record) {
  if (record?.polarity === "positive") return "like";
  if (record?.polarity === "negative") return "dislike";
  return ["question", "other", "drawing", "text"].includes(record?.kind) ? record.kind : null;
}

/** A drawing or a text box: no passage, no other kind to choose. */
export const isPageMark = (record) => record?.kind === "drawing" || record?.kind === "text";
/** A comment (kind "other") never goes to agents, so it has no star (§14). */
export const canStar = (record) => record?.kind !== "other";
export const isStarred = (record) => canStar(record) && record?.starred === true;
/** A question or another comment can be resolved (§9); a like, a dislike or a page mark cannot. */
export const canResolve = (record) => (record?.kind === "question" || record?.kind === "other");

/** As the Mac keeps a comment: trimmed, at most 4000 characters (code points, as the server counts). */
export function cleanComment(text) {
  return Array.from(String(text ?? "").trim()).slice(0, MAX_COMMENT).join("");
}

export const timestamp = (ms) => new Date(ms).toISOString();

/**
 * The next write of `record`: revision + 1, `updated_at` now but never at or before the stored one
 * (so a device whose clock runs behind still wins with its own next write), this origin.
 */
export function nextWrite(record, origin, now = Date.now()) {
  let at = now;
  const previous = Date.parse(record.updated_at || "");
  if (Number.isFinite(previous) && previous >= at) at = previous + 1;
  return { ...record, revision: (record.revision || 1) + 1, updated_at: timestamp(at), origin_id: origin };
}

/** The record as `choice` ("like", "dislike", "question", "other"): polarity and kind together (§9). */
export function withChoice(record, choice) {
  const next = { ...record };
  if (choice === "like" || choice === "dislike") {
    next.polarity = choice === "like" ? "positive" : "negative";
    delete next.kind;
    // A like or a dislike has no resolution.
    delete next.resolved_at;
  } else if (choice === "question" || choice === "other") {
    next.polarity = "neutral";
    next.kind = choice;
  } else {
    throw new Error(`Feedback cannot become ${choice}`);
  }
  // A record made a comment loses its star (§14).
  if (choice === "other") delete next.starred;
  return next;
}

/** Starred is `true`; unstarred is no field at all, as every record from before stars (§14). */
export function withStar(record, starred) {
  const next = { ...record };
  if (starred && canStar(next)) next.starred = true;
  else delete next.starred;
  return next;
}

/** A valid picture of §12: an object, a picture type and its whole size in pixels. */
export function validPicture(picture) {
  const side = (value) => Number.isInteger(value) && value >= 1 && value <= 20000;
  return !!picture && SHA256.test(picture.object_sha256 || "")
    && (picture.media_type === "image/png" || picture.media_type === "image/jpeg")
    && side(picture.width) && side(picture.height);
}

export function picturesOf(record) {
  if (!record || record.kind === "drawing" || !Array.isArray(record.pictures)) return [];
  return record.pictures.filter(validPicture);
}

/** No list (or an empty one) is no picture; the same object twice is one picture. */
export function withPictures(record, pictures) {
  const next = { ...record };
  const seen = new Set();
  const kept = (pictures || []).filter((p) => validPicture(p) && !seen.has(p.object_sha256) && seen.add(p.object_sha256))
    .slice(0, MAX_PICTURES).map((p) => ({ ...p }));
  if (kept.length && next.kind !== "drawing") next.pictures = kept;
  else delete next.pictures;
  return next;
}

/** What the editor shows of a record: {choice, comment, starred, pictures}. */
export function draftOf(record) {
  return { choice: choiceOf(record), comment: record.comment || "", starred: isStarred(record), pictures: picturesOf(record) };
}

const content = (record) => JSON.stringify([
  record.polarity, record.kind || null, record.comment || "", isStarred(record), record.resolved_at || null,
  picturesOf(record).map((p) => p.object_sha256),
]);

/**
 * `record` with the editor's draft applied ({choice, comment, starred, pictures?}; pictures left out
 * keeps the record's own), before it is written; a page mark keeps its kind.
 */
export function applyDraft(record, draft) {
  let next = { ...record };
  if (!isPageMark(record) && draft.choice && draft.choice !== choiceOf(record)) next = withChoice(next, draft.choice);
  next.comment = cleanComment(draft.comment);
  if (Array.isArray(draft.pictures)) next = withPictures(next, draft.pictures);
  return withStar(next, !!draft.starred);
}

/**
 * Whether a draft is something to keep, as the Mac decides when its editor closes: a question or a
 * comment is its text or its pictures; a new like or dislike is kept when it has text, pictures or the
 * star (Like and Dislike on the selection bar save at once, without the editor).
 */
export function worthKeeping(draftRecord, isNew) {
  const said = !!cleanComment(draftRecord.comment) || picturesOf(draftRecord).length > 0;
  if (canResolve(draftRecord)) return said;
  return isNew ? said || isStarred(draftRecord) : true;
}

/**
 * The write the editor's draft makes of the saved `record`: an update (revision + 1), or null when
 * nothing changed or what is left is not a record to keep (an emptied comment stays as it was).
 */
export function editFromDraft(record, draft, origin, now = Date.now()) {
  const next = applyDraft(record, draft);
  if (content(next) === content(record) || !worthKeeping(next, false)) return null;
  const write = nextWrite(next, origin, now);
  write.deleted = false;
  delete write.deleted_at;
  return write;
}

/** The record resolved (or open again: `resolved` false), an update. */
export function resolve(record, resolved, origin, now = Date.now()) {
  const next = nextWrite(record, origin, now);
  if (resolved) next.resolved_at = next.updated_at;
  else delete next.resolved_at;
  return next;
}

/** The tombstone of `record` (delete is sticky, §3). */
export function remove(record, origin, now = Date.now()) {
  const next = nextWrite(record, origin, now);
  next.deleted = true;
  next.deleted_at = next.updated_at;
  return next;
}

/** Undo of a delete: a write with revision + 1, not deleted (§3). */
export function restore(tombstone, origin, now = Date.now()) {
  const next = nextWrite(tombstone, origin, now);
  next.deleted = false;
  delete next.deleted_at;
  return next;
}

/** Whether `anchor` is the passage `record` already has: the same quote on the same PDF. */
export function samePassage(record, anchor) {
  const exact = (a) => a?.quote?.exact || "";
  const pdf = (a) => (a?.pdf?.pdf_sha256 || "").toLowerCase();
  return !!exact(anchor) && exact(record.anchor) === exact(anchor) && pdf(record.anchor) === pdf(anchor);
}

/**
 * Change passage: a new record on `anchor` with the feedback of `current` (its kind, comment, star,
 * pictures and resolution), and the tombstone of `current`, written together. `stamp` is the new
 * record's review_version.
 */
export function replacePassage(current, anchor, { feedbackId, origin, now = Date.now(), stamp = null }) {
  if (isPageMark(current)) throw new Error("A drawing or a text box has no passage to change.");
  if (current.deleted) throw new Error("This feedback was deleted.");
  const at = timestamp(now);
  let created = {
    schema_version: 1,
    feedback_id: feedbackId,
    polarity: current.polarity,
    comment: cleanComment(current.comment),
    anchor,
    revision: 1,
    created_at: at,
    updated_at: at,
    created_origin_id: origin,
    origin_id: origin,
    deleted: false,
  };
  if (current.kind) created.kind = current.kind;
  if (current.kind && current.resolved_at) created.resolved_at = current.resolved_at;
  if (current.view) created.view = current.view;
  created = withStar(withPictures(created, picturesOf(current)), isStarred(current));
  if (stamp) created.review_version = stamp;
  return { created, tombstone: remove(current, origin, now) };
}

/** Undo of Change passage: the new record goes and the old one comes back. */
export function undoReplacement({ created, tombstone }, origin, now = Date.now()) {
  return [remove(created, origin, now), restore(tombstone, origin, now)];
}

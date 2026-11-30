// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The review folds, as the phone computes them (thoughts-android data/review: ReviewStore.kt
// nextSchedule/foldHistories, ReviewSkip.kt, ReviewRetirement.kt, ReviewCardKinds.kt) and as
// protocol/review-card-kinds.md and review-card-retire.md specify them. Pure functions of the
// card records, their review events and the Project catalogue: arrival order does not matter.

import { parseTime } from "./dom.js";

const MINUTE = 60000;
const DAY = 86400000;
const MAX_INTERVAL_DAYS = 365;
const CURRENT_SCHEDULER_VERSION = 2;
const LEARN_AHEAD_MS = 20 * MINUTE;
export const PROJECT_MAX_INTERVAL_MS = 7 * DAY;

const RATINGS = new Set(["hard", "good", "easy", "again", "delete", "retained", "next_week", "next_day", "ten_minutes", "custom_interval"]);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const str = (value) => (typeof value === "string" ? value : "");
const daysBetween = (from, to) => Math.floor((to - from) / DAY);

function schedule(dueAt, intervalDays, extra = {}) {
  return { dueAt, intervalDays, deleted: false, learningStep: null, relearning: false, previousIntervalDays: 0, retained: false, fixedInterval: false, ...extra };
}

function reviewInterval(previousDays, rating) {
  let days;
  if (rating === "hard") days = Math.max(1, Math.round(previousDays * 1.2));
  else if (rating === "good") days = Math.max(previousDays + 1, Math.round(previousDays * 2.5));
  else days = Math.max(previousDays + 1, Math.round(previousDays * 4.0));
  return Math.min(days, MAX_INTERVAL_DAYS);
}

function legacyNextSchedule(previous, rating, at) {
  if (rating === "delete") return schedule(at, 0, { deleted: true });
  if (rating === "again") {
    const previousReviewDays = !previous || previous.deleted ? 0 : previous.intervalDays > 0 ? previous.intervalDays : previous.previousIntervalDays;
    return schedule(at + 10 * MINUTE, 0, { relearning: previousReviewDays > 0, previousIntervalDays: previousReviewDays });
  }
  const previousDays = previous && !previous.deleted ? previous.intervalDays : 0;
  let interval;
  if (rating === "hard") interval = previousDays <= 0 ? 1 : Math.max(1, Math.round(previousDays * 1.2));
  else if (rating === "good") interval = previousDays <= 0 ? 3 : Math.max(previousDays + 1, Math.round(previousDays * 2.5));
  else interval = previousDays <= 0 ? 7 : Math.max(previousDays + 1, Math.round(previousDays * 4.0));
  interval = Math.min(interval, MAX_INTERVAL_DAYS);
  return schedule(at + interval * DAY, interval);
}

/** ReviewStore.nextSchedule. */
export function nextSchedule(previous, rating, at, schedulerVersion = CURRENT_SCHEDULER_VERSION, scheduledDueAt = null) {
  switch (rating) {
    case "custom_interval": return schedule(scheduledDueAt, daysBetween(at, scheduledDueAt), { fixedInterval: true });
    case "retained": return schedule(at, 0, { retained: true });
    case "next_week": return schedule(at + 7 * DAY, 7, { fixedInterval: true });
    case "next_day": return schedule(at + DAY, 1, { fixedInterval: true });
    case "ten_minutes": return schedule(at + 10 * MINUTE, 0, { fixedInterval: true });
    default: break;
  }
  if (schedulerVersion < CURRENT_SCHEDULER_VERSION) return legacyNextSchedule(previous, rating, at);
  if (rating === "delete") return schedule(at, 0, { deleted: true });
  const learningStep = previous?.learningStep ?? (previous && previous.intervalDays === 0 ? 0 : null);
  const isLearning = learningStep !== null && learningStep !== undefined;
  const isRelearning = previous?.relearning === true;
  const previousReviewDays = !previous || previous.deleted ? 0 : isLearning ? previous.previousIntervalDays : previous.intervalDays;
  const learning = (delayMinutes, step, relearning, previousIntervalDays) =>
    schedule(at + delayMinutes * MINUTE, 0, { learningStep: step, relearning, previousIntervalDays });
  const review = (days) => schedule(at + days * DAY, days);
  if (!previous || isLearning) {
    const relearning = !!previous && isRelearning;
    switch (rating) {
      case "again": return learning(relearning ? 10 : 1, 0, relearning, previousReviewDays);
      case "hard": return learning(relearning ? 15 : learningStep === 1 ? 10 : 6, learningStep ?? 0, relearning, previousReviewDays);
      case "good":
        if (relearning) return review(1);
        if (learningStep === 1) return review(3);
        return learning(10, 1, false, 0);
      case "easy": return review(relearning && previousReviewDays > 0 ? reviewInterval(previousReviewDays, rating) : 7);
      default: return previous;
    }
  }
  if (rating === "again") return learning(10, 0, true, previousReviewDays);
  return review(reviewInterval(previousReviewDays, rating));
}

function applyIntervalSelection(event, previous, at) {
  if (event.interval_action !== "set") return null;
  const unit = str(event.interval_unit);
  const never = unit === "never";
  if (!never && !["minutes", "hours", "days", "weeks", "months", "date"].includes(unit)) return null;
  if (!never && unit !== "date" && !/^(?:\d+(?:[.,]\d*)?|[.,]\d+)$/.test(str(event.interval_amount).trim())) return null;
  let due = at;
  if (!never) {
    due = parseTime(event.scheduled_due_at);
    if (due === null || due <= at) return null;
  }
  const days = never ? 0 : daysBetween(at, due);
  return { ...(previous || schedule(due, days)), dueAt: due, intervalDays: days, retained: never, fixedInterval: true, learningStep: null, relearning: false };
}

function uniqueEvents(events) {
  const byId = new Map();
  for (const event of events) {
    const id = str(event?.event_id);
    if (id && !byId.has(id)) byId.set(id, event);
  }
  return byId;
}

const historyOrder = (a, b) => (a.at - b.at) || (str(a.event.event_id) < str(b.event.event_id) ? -1 : str(a.event.event_id) > str(b.event.event_id) ? 1 : 0);

/**
 * The schedule of one card from its events: {schedule (null when never answered), lastReviewedAt,
 * reviewCount, latestAnswer, suggestedMs (the interval the phone would preselect)}.
 */
export function foldHistory(cardId, events) {
  const unique = uniqueEvents(events.filter((e) => e.card_id === cardId));
  const retracted = new Set();
  for (const event of unique.values()) {
    const target = unique.get(str(event.retracted_event_id));
    if (target && target.card_id === cardId && RATINGS.has(str(target.rating)) && target.rating !== "delete") retracted.add(target.event_id);
  }
  const ordered = [...unique.values()]
    .map((event) => ({ event, at: parseTime(event.reviewed_at) }))
    .filter((entry) => entry.at !== null)
    .sort(historyOrder);
  let current = null;
  let lastReviewedAt = null;
  let reviewCount = 0;
  let suggestedMs = null;
  for (const { event, at } of ordered) {
    if (retracted.has(event.event_id) || "queue_action" in event) continue;
    if (current?.deleted) continue;
    if (event.interval_action === "set") {
      const selected = applyIntervalSelection(event, current, at);
      if (selected) current = selected;
      continue;
    }
    const rating = str(event.rating);
    if (!RATINGS.has(rating)) continue;
    const scheduledDueAt = parseTime(event.scheduled_due_at);
    if (rating === "custom_interval" && !(scheduledDueAt !== null && scheduledDueAt > at)) continue;
    const version = Number.isInteger(event.scheduler_version) ? event.scheduler_version : 0;
    current = nextSchedule(current, rating, at, version, scheduledDueAt);
    if (rating !== "delete" && rating !== "retained" && current && current.dueAt > at) suggestedMs = 2 * (current.dueAt - at);
    lastReviewedAt = at;
    if (rating !== "delete") reviewCount++;
  }
  return { schedule: current, lastReviewedAt, reviewCount, suggestedMs };
}

/** review-card-retire.md §4: {retired, retiredAt, retireEventId}. */
export function retiredState(cardId, events) {
  const own = [...uniqueEvents(events.filter((e) => e.card_id === cardId)).values()];
  const undone = new Set(own.filter((e) => e.queue_action === "undo_retire").map((e) => str(e.undone_event_id)));
  const actions = own
    .filter((e) => (e.queue_action === "retire" || e.queue_action === "restore") && !undone.has(e.event_id))
    .map((event) => ({ event, at: parseTime(event.reviewed_at) }))
    .filter((entry) => entry.at !== null)
    .sort(historyOrder);
  const latest = actions[actions.length - 1];
  if (latest?.event.queue_action === "retire") return { retired: true, retiredAt: latest.at, retireEventId: latest.event.event_id };
  return { retired: false, retiredAt: null, retireEventId: null };
}

/** ReviewSkip.reviewSkippedUntil for one card: skips from before its last review do not count. */
export function skippedUntil(cardId, events, lastReviewedAt) {
  const actions = [];
  for (const event of events) {
    if (event.card_id !== cardId) continue;
    const action = event.queue_action;
    if (action !== "skip" && action !== "undo_skip") continue;
    if (event.schema_version !== 3 || !UUID.test(str(event.event_id)) || !UUID.test(str(event.skip_id))) continue;
    const at = parseTime(event.reviewed_at);
    if (at === null) continue;
    const until = action === "skip" ? parseTime(event.skip_until) : null;
    if (action === "skip" && (until === null || until <= at)) continue;
    if (action === "skip" && lastReviewedAt !== null && at < lastReviewedAt) continue;
    actions.push({ skipId: event.skip_id.toLowerCase(), undo: action === "undo_skip", until, at });
  }
  const undone = new Set(actions.filter((a) => a.undo).map((a) => a.skipId));
  const remaining = actions.filter((a) => !a.undo && !undone.has(a.skipId))
    .sort((a, b) => (a.at - b.at) || (a.skipId < b.skipId ? -1 : a.skipId > b.skipId ? 1 : 0) || (a.until - b.until));
  return remaining.length ? remaining[remaining.length - 1].until : null;
}

// ---------- Knowledge cards and project cards (review-card-kinds.md §3, §4, §6) ----------

export function cardDocumentId(card) {
  const primary = card?.primary || {};
  return str(primary.pdf_document_id) || str(primary.document_id);
}

export function cardPdfFilename(card) {
  const stem = str(card?.primary?.pdf_stem) || str(card?.pdf_stem);
  return stem ? stem + ".pdf" : "";
}

export function cardProjects(card, projects) {
  const documentId = cardDocumentId(card);
  const filename = cardPdfFilename(card);
  return (projects || []).filter((project) => {
    const documents = [...(project.documents || []), ...(project.unpublished_documents || [])].filter((d) => d && typeof d === "object");
    return (documentId && documents.some((d) => d.document_id === documentId)) ||
      (filename && (filename === project.target || documents.some((d) => d.filename === filename)));
  });
}

const KINDS = new Set(["knowledge", "project"]);

export function cardKind(card, events, projects) {
  const cardId = str(card.card_id);
  const held = cardProjects(card, projects);
  const kindEvents = [...uniqueEvents(events.filter((e) => e.card_id === cardId)).values()]
    .filter((e) => e.queue_action === "set_review_kind" && ["knowledge", "project", "follow_project"].includes(e.review_kind))
    .map((event) => ({ event, at: parseTime(event.reviewed_at) }))
    .filter((entry) => entry.at !== null)
    .sort(historyOrder);
  const latest = kindEvents[kindEvents.length - 1]?.event;
  const projectIds = held.map((p) => p.id);
  if (latest && KINDS.has(latest.review_kind)) return { kind: latest.review_kind, source: "card", projectIds };
  if (!latest && KINDS.has(card.review_kind)) return { kind: card.review_kind, source: "card", projectIds };
  if (!held.length) return { kind: "knowledge", source: "default", projectIds };
  return { kind: held.some((p) => p.review_kind === "project") ? "project" : "knowledge", source: "project", projectIds };
}

/** §6.1: the card's latest answer (a rating other than delete, no queue action, not retracted). */
export function latestAnswer(cardId, events) {
  const own = [...uniqueEvents(events.filter((e) => e.card_id === cardId)).values()];
  const retracted = new Set(own.map((e) => str(e.retracted_event_id)).filter(Boolean));
  const answers = own
    .filter((e) => str(e.rating) && e.rating !== "delete" && !("queue_action" in e) && !retracted.has(e.event_id))
    .map((event) => ({ event, at: parseTime(event.reviewed_at) }))
    .filter((entry) => entry.at !== null)
    .sort(historyOrder);
  return answers[answers.length - 1] || null;
}

/** §6.3: the passage an answer is given on, or null. */
export function passageStamp(card) {
  const anchor = card?.primary?.source_anchor;
  if (!anchor || typeof anchor !== "object" || anchor.version !== 2) return null;
  const segments = anchor.segments;
  if (!Array.isArray(segments) || segments.length === 0) return null;
  const stamp = [];
  for (const segment of segments) {
    if (!segment || typeof segment.segment_id !== "string" || typeof segment.content_sha256 !== "string") return null;
    stamp.push({ segment_id: segment.segment_id, content_sha256: segment.content_sha256 });
  }
  return { segments: stamp };
}

function segmentMap(stamp) {
  const segments = stamp?.segments;
  if (!Array.isArray(segments) || !segments.length) return null;
  const map = new Map();
  for (const segment of segments) {
    if (!segment || typeof segment.segment_id !== "string" || typeof segment.content_sha256 !== "string") return null;
    map.set(segment.segment_id, segment.content_sha256);
  }
  return map;
}

function sameMap(a, b) {
  if (a.size !== b.size) return false;
  for (const [key, value] of a) if (b.get(key) !== value) return false;
  return true;
}

export function passageChange(card, answer) {
  if (!answer) return { changed: false, at: null };
  const seen = segmentMap(answer.event.passage);
  const current = segmentMap(passageStamp(card));
  if (!seen || !current || sameMap(seen, current)) return { changed: false, at: null };
  const updatedAt = parseTime(card.updated_at);
  return { changed: true, at: updatedAt !== null && updatedAt > answer.at ? updatedAt : answer.at };
}

/**
 * §6.2/§6.3: the card's due time by its kind from what the knowledge schedule gives
 * (`scheduledDueAt`, null when not scheduled); a never-answered card keeps it.
 */
export function kindDueAt(card, events, projects, scheduledDueAt) {
  const own = events.filter((e) => e.card_id === card.card_id);
  if (cardKind(card, own, projects).kind !== "project") return scheduledDueAt;
  const answer = latestAnswer(card.card_id, own);
  if (!answer) return scheduledDueAt;
  let due = answer.at + PROJECT_MAX_INTERVAL_MS;
  if (scheduledDueAt !== null && scheduledDueAt !== undefined) due = Math.min(due, scheduledDueAt);
  const passage = passageChange(card, answer);
  if (passage.changed) due = Math.min(due, passage.at);
  return due;
}

// ---------- The card list for review ----------

const REPAIRING = new Set(["queued", "retry", "running", "updating", "needs_attention"]);
const BAD_LINK = new Set(["linking_failed", "failed", "pending", "unavailable", "ambiguous", "pending_server_link"]);

/** primary.answer_region_override when it was drawn on the card's PDF, else primary.regions, else page + rect. */
export function cardRegions(card) {
  const primary = card.primary || {};
  const valid = (r) => r && Number.isInteger(r.page) && r.page >= 1 && Array.isArray(r.rect) && r.rect.length === 4 &&
    r.rect.every(Number.isFinite) && r.rect[0] >= 0 && r.rect[1] >= 0 && r.rect[2] <= 1 && r.rect[3] <= 1 &&
    r.rect[0] < r.rect[2] && r.rect[1] < r.rect[3];
  const override = primary.answer_region_override;
  if (override && override.pdf_sha256 === primary.pdf_sha256 && Array.isArray(override.regions) &&
      override.regions.length && override.regions.every(valid)) return override.regions.map((r) => ({ page: r.page, rect: r.rect }));
  if (Array.isArray(primary.regions) && primary.regions.length) {
    const regions = primary.regions.filter(valid);
    return regions.length === primary.regions.length ? regions.map((r) => ({ page: r.page, rect: r.rect })) : [];
  }
  if (Number.isInteger(primary.page) && valid({ page: primary.page, rect: primary.rect })) return [{ page: primary.page, rect: primary.rect }];
  return [];
}

/**
 * Every card the person can review, with its state: [{card, id, question, filename, pdfSha256,
 * regions, wholeDocument, kind, projectIds, history, retired, deleted, skippedUntil, dueAt,
 * answered, passageChanged, offered, reason}]. `offered` follows the phone's activeCards: approved,
 * not deleted, retired or retained, its document published, its PDF the current one, not being
 * placed, with an area to show.
 */
export function foldCards({ cards, events, exclusions = [], projects = [], publications = new Map(), unpublished = new Set(), now = Date.now() }) {
  const eventsByCard = new Map();
  for (const event of events) {
    const id = str(event.card_id);
    if (!eventsByCard.has(id)) eventsByCard.set(id, []);
    eventsByCard.get(id).push(event);
  }
  const result = [];
  for (const card of cards) {
    const id = str(card.card_id);
    if (!UUID.test(id) || card.deleted === true || card.status === "candidate") continue;
    const primary = card.primary || {};
    const question = str(primary.question).trim();
    if (!question) continue;
    const own = eventsByCard.get(id) || [];
    const history = foldHistory(id, own);
    const retired = retiredState(id, own);
    const kind = cardKind(card, own, projects);
    const answer = latestAnswer(id, own);
    const passage = passageChange(card, answer);
    const filename = cardPdfFilename(card);
    const pdfSha256 = str(primary.pdf_sha256).toLowerCase();
    const wholeDocument = primary.scope === "document";
    const regions = wholeDocument ? [] : cardRegions(card);
    const skipUntil = skippedUntil(id, own, history.lastReviewedAt);
    const deleted = history.schedule?.deleted === true;

    // Due time: the knowledge schedule, capped for project cards (§6.2, §6.3).
    const scheduled = history.schedule ? history.schedule.dueAt : (parseTime(card.initial_due_at) ?? parseTime(card.created_at) ?? now);
    const neverAnswered = !history.schedule;
    const dueAt = kindDueAt(card, own, projects, scheduled);
    const learning = history.schedule && history.schedule.intervalDays === 0 && history.schedule.learningStep !== null && !history.schedule.fixedInterval;
    const isDue = neverAnswered ? !(parseTime(card.initial_due_at) > now)
      : dueAt <= now || (learning && dueAt <= now + LEARN_AHEAD_MS);

    const publication = publications.get(filename);
    const reanchor = card.projection || card.reanchor || {};
    let reason = "";
    if (card.status !== "approved") reason = "not approved";
    else if (deleted) reason = "deleted";
    else if (retired.retired) reason = "retired";
    else if (history.schedule?.retained) reason = "kept without review";
    else if (unpublished.has(str(primary.document_id) || str(primary.pdf_document_id))) reason = "document unpublished";
    else if (primary.created_in === "html_attachment" || primary.created_in === "html" && !primary.rect) reason = "made in an HTML page";
    else if (REPAIRING.has(str(reanchor.state)) || card.status === "needs_reanchor") reason = "being placed on the PDF";
    else if (BAD_LINK.has(str(card.source_link?.state))) reason = "not linked to its source";
    else if (!publication) reason = "PDF not in the Library";
    else if (publication.sha256.toLowerCase() !== pdfSha256) reason = "waiting for the current PDF";
    else if (!wholeDocument && regions.length === 0) reason = "no answer area";
    else if (exclusions.some((x) => (str(x.page_visual_sha256) && x.page_visual_sha256 === primary.page_visual_sha256) ||
      (x.pdf_stem === primary.pdf_stem && x.page === primary.page))) reason = "page excluded";
    const offered = reason === "";
    result.push({
      card, id, question, filename, pdfSha256, regions, wholeDocument,
      kind: kind.kind, kindSource: kind.source, projectIds: kind.projectIds,
      history, retired: retired.retired, deleted, skippedUntil: skipUntil,
      dueAt, neverAnswered, isDue, answered: !!answer, latestAnswerAt: answer?.at ?? null,
      passageChanged: kind.kind === "project" && passage.changed, offered, reason,
    });
  }
  return result;
}

/** The due cards of a review entry, oldest due first, never-answered ones after the due ones. */
export function dueQueue(folded, { kind = null, projectId = null, now = Date.now() } = {}) {
  return folded
    .filter((c) => c.offered && c.isDue && !(c.skippedUntil && c.skippedUntil > now))
    .filter((c) => !kind || c.kind === kind)
    .filter((c) => !projectId || c.projectIds.includes(projectId))
    .sort((a, b) => {
      const bucket = (c) => (c.neverAnswered ? 1 : c.dueAt <= now ? 0 : 2);
      return (bucket(a) - bucket(b)) || (a.dueAt - b.dueAt) || (a.id < b.id ? -1 : 1);
    });
}

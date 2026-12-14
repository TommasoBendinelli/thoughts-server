// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The Library as this client reads it: the Project catalogue (GET /v1/library/projects), the
// current PDFs (GET /v2/library publications), the folders' web pages (GET /v1/html-pages), the
// pending agent proposals per PDF (GET /v1/agent-proposals/summary, web-proposals.md) and the
// records (GET /v1/projections: review cards, review events, exclusions, document feedback). Loaded once and kept for a minute; records this
// client writes are added locally at once, so folds see them before the next load.

import { ApiError, getJson } from "./api.js";
import { fetchProposalCounts } from "./proposals.js";

const FRESH_MS = 60000;

class LibraryData {
  constructor() {
    this.projects = [];
    this.projectsError = null;
    this.publications = new Map(); // filename -> LibraryEntry
    this.pages = []; // every folder's web pages (protocol/html-pages.md 2)
    this.cards = [];
    this.events = [];
    this.exclusions = [];
    this.feedback = [];
    this.proposalCounts = new Map(); // filename -> pending agent proposals
    this.loadedAt = 0;
    this.loading = null;
    this.listeners = new Set();
    this.localEvents = new Map(); // event_id -> payload written here, until the server lists it
    this.localFeedback = new Map();
  }

  subscribe(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit() { for (const fn of this.listeners) fn(this); }

  get loaded() { return this.loadedAt > 0; }

  reset() {
    this.projects = []; this.publications = new Map(); this.pages = []; this.cards = []; this.events = []; this.exclusions = [];
    this.feedback = []; this.proposalCounts = new Map(); this.loadedAt = 0; this.loading = null;
    this.localEvents.clear(); this.localFeedback.clear();
  }

  /** Loads everything unless it is fresh; `force` always asks the server. */
  load({ force = false } = {}) {
    if (!force && this.loaded && Date.now() - this.loadedAt < FRESH_MS) return Promise.resolve(this);
    if (this.loading) return this.loading;
    this.loading = (async () => {
      const [catalogue, library, projections, listing, proposalCounts] = await Promise.all([
        getJson("/v1/library/projects").catch((error) => {
          // A server without Library projects (503) still has PDFs and cards.
          if (error instanceof ApiError && (error.status === 503 || error.status === 404)) return { projects: [], error };
          throw error;
        }),
        getJson("/v2/library"),
        getJson("/v1/projections"),
        // Web pages are a part of the Library list only: without them it still opens.
        getJson("/v1/html-pages").catch(() => ({ pages: [] })),
        // So are the proposal counts (a server without them answers null).
        fetchProposalCounts().catch(() => null),
      ]);
      this.proposalCounts = proposalCounts || new Map();
      this.projects = catalogue.projects || [];
      this.projectsError = catalogue.error || null;
      this.publications = new Map((library.publications || []).map((p) => [p.filename, p]));
      this.pages = Array.isArray(listing?.pages) ? listing.pages : [];
      const cards = [];
      const events = [];
      const exclusions = [];
      const feedback = [];
      for (const record of projections.projections || []) {
        if (record.deleted) continue;
        if (record.entity_type === "review_card") cards.push(record.payload);
        else if (record.entity_type === "review_event") events.push(record.payload);
        else if (record.entity_type === "review_exclusion") exclusions.push(record.payload);
        else if (record.entity_type === "document_feedback") feedback.push(record.payload);
      }
      const serverEvents = new Set(events.map((e) => e.event_id));
      for (const [id, event] of this.localEvents) {
        if (serverEvents.has(id)) this.localEvents.delete(id);
        else events.push(event);
      }
      const serverFeedback = new Map(feedback.map((f) => [f.feedback_id, f]));
      for (const [id, record] of this.localFeedback) {
        const stored = serverFeedback.get(id);
        if (stored && (stored.revision || 0) >= (record.revision || 0)) this.localFeedback.delete(id);
        else if (stored) feedback.splice(feedback.indexOf(stored), 1, record);
        else feedback.push(record);
      }
      this.cards = cards;
      this.events = events;
      this.exclusions = exclusions;
      this.feedback = feedback.filter((f) => !f.deleted);
      this.loadedAt = Date.now();
      this.emit();
      return this;
    })().finally(() => { this.loading = null; });
    return this.loading;
  }

  /** The current PDFs again (GET /v2/library), e.g. to see a rebuilt PDF arrive. */
  async refreshPublications() {
    const library = await getJson("/v2/library");
    this.publications = new Map((library.publications || []).map((p) => [p.filename, p]));
    this.emit();
    return this.publications;
  }

  setProposalCount(filename, count) {
    if ((this.proposalCounts.get(filename) || 0) === count) return;
    if (count) this.proposalCounts.set(filename, count); else this.proposalCounts.delete(filename);
    this.emit();
  }

  addLocalEvent(event) {
    this.localEvents.set(event.event_id, event);
    this.events.push(event);
    this.emit();
  }

  putLocalFeedback(record) {
    this.putLocalFeedbackBatch([record]);
  }

  putLocalFeedbackBatch(records) {
    const ids = new Set(records.map((record) => record.feedback_id));
    this.feedback = this.feedback.filter((f) => !ids.has(f.feedback_id));
    for (const record of records) {
      this.localFeedback.set(record.feedback_id, record);
      if (!record.deleted) this.feedback.push(record);
    }
    this.emit();
  }

  /** Document IDs a Project lists as unpublished: their cards are not offered for review. */
  get unpublished() {
    const ids = new Set();
    for (const project of this.projects) {
      for (const doc of project.unpublished_documents || []) if (doc?.document_id) ids.add(doc.document_id);
    }
    return ids;
  }

  /** The catalogue entry of a PDF ({project, document}) by filename, or null. */
  documentEntry(filename) {
    for (const project of this.projects) {
      const doc = (project.documents || []).find((d) => d.filename === filename) ||
        (project.unpublished_documents || []).find((d) => d.filename === filename);
      if (doc) return { project, document: doc };
    }
    return null;
  }

  displayName(filename) {
    const entry = this.documentEntry(filename);
    const metaName = this.publications.get(filename)?.metadata?.display_name;
    return metaName || entry?.document?.name || filename.replace(/\.pdf$/i, "");
  }

  /** Whether a PDF is built from sources (a review_version stamp's source_built). */
  sourceBuilt(filename, card = null) {
    const pub = this.publications.get(filename);
    const kind = pub?.metadata?.kind;
    if (kind === "unlinked") return false;
    if (kind) return true;
    if (pub) return !!pub.project;
    return !!(card?.primary?.source_anchor || card?.primary?.source_file);
  }
}

export const libraryData = new LibraryData();

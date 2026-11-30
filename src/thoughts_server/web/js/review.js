// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The Review tab: the due cards of the two review entries (Study: knowledge cards, Projects:
// project cards; protocol/review-card-kinds.md §7) and a review session: the card's PDF at its page
// with the answer areas covered, the question, Reveal, then when to see it again and Next, which
// records the answer as the phone does (a custom_interval review_event sent by POST /v1/operations).

import { describeError, session } from "./api.js";
import { clear, fill, formatDay, formatRelative, h, stateView, toast, uuid4 } from "./dom.js";
import { libraryData } from "./library-data.js";
import { outbox } from "./outbox.js";
import { PROJECT_MAX_INTERVAL_MS, dueQueue, foldCards, passageStamp } from "./review-fold.js";
import { PdfViewer, pdfBytes } from "./viewer.js";

const DAY = 86400000;

export function foldNow(now = Date.now()) {
  return foldCards({
    cards: libraryData.cards,
    events: libraryData.events,
    exclusions: libraryData.exclusions,
    projects: libraryData.projects,
    publications: libraryData.publications,
    unpublished: libraryData.unpublished,
    now,
  });
}

/** Due counts for the tab: {knowledge, project, total}. */
export function dueCounts(folded = foldNow()) {
  const due = dueQueue(folded);
  const project = due.filter((c) => c.kind === "project").length;
  return { knowledge: due.length - project, project, total: due.length };
}

export function mount(container, route) {
  if (route.view === "session") return new ReviewSession(container, route.query).unmount;
  return mountOverview(container);
}

// ---------- Overview ----------

function mountOverview(container) {
  const body = h("div");
  const reload = h("button", { class: "btn small", type: "button" }, "Reload");
  const pending = h("div");
  clear(container).append(h("div", { class: "page" },
    h("div", { class: "page-head" }, h("h1", { text: "Review" }), reload), pending, body));
  let alive = true;
  const drawPending = () => {
    const text = outbox.describeState();
    pending.replaceChildren(text ? h("p", { class: "notice warn", style: "margin-bottom:14px" }, text) : "");
  };
  const draw = () => { if (alive) body.replaceChildren(renderOverview()); };
  const load = (force) => {
    if (!libraryData.loaded) body.replaceChildren(stateView({ text: "Loading your cards…", loading: true }));
    libraryData.load({ force }).then(draw, (error) => {
      if (!alive) return;
      if (libraryData.loaded) { toast(describeError(error), "error"); draw(); return; }
      body.replaceChildren(stateView({ title: "Cards did not load", text: describeError(error), error: true,
        action: h("button", { class: "btn", on: { click: () => load(true) } }, "Try again") }));
    });
  };
  reload.addEventListener("click", () => load(true));
  const unsubscribe = outbox.subscribe(drawPending);
  drawPending();
  load(false);
  return () => { alive = false; unsubscribe(); };
}

function renderOverview() {
  const now = Date.now();
  const folded = foldNow(now);
  const due = dueQueue(folded, { now });
  const knowledge = due.filter((c) => c.kind === "knowledge");
  const project = due.filter((c) => c.kind === "project");
  const projectChoices = libraryData.projects
    .map((p) => ({ project: p, active: folded.filter((c) => c.kind === "project" && c.offered && c.projectIds.includes(p.id)),
      due: project.filter((c) => c.projectIds.includes(p.id)).length }))
    .filter((choice) => choice.active.length > 0);
  const select = h("select", { class: "input", "aria-label": "Which Project", style: "min-height:36px;padding:4px 10px" },
    h("option", { value: "" }, `All Projects · ${project.length} due`),
    projectChoices.map(({ project: p, due: n }) => h("option", { value: p.id }, `${p.name} · ${n} due`)));
  const startProjects = h("a", { class: "btn primary", href: "#/review/session?kind=project" }, "Start");
  select.addEventListener("change", () => {
    startProjects.href = "#/review/session?kind=project" + (select.value ? `&project=${encodeURIComponent(select.value)}` : "");
  });
  const entry = (title, text, count, start, extra = null) => h("section", { class: "card entry" },
    h("div", { class: "row" }, h("h2", { text: title }), h("span", { class: "chip", text: text })),
    h("div", { class: "big", text: String(count) }),
    h("p", { class: "muted small", text: count === 1 ? "card due now" : "cards due now" }),
    extra,
    count > 0 ? start : h("span", { class: "btn", "aria-disabled": "true", style: "opacity:.5" }, "Nothing due"));

  const upcoming = folded
    .filter((c) => c.offered && !c.isDue)
    .sort((a, b) => a.dueAt - b.dueAt)
    .slice(0, 8);
  const waiting = folded.filter((c) => !c.offered && !c.deleted && !c.retired && c.card.status === "approved");
  const reasons = new Map();
  for (const c of waiting) reasons.set(c.reason, (reasons.get(c.reason) || 0) + 1);

  return h("div", {},
    h("div", { class: "entries" },
      entry("Study", "Knowledge cards", knowledge.length, h("a", { class: "btn primary", href: "#/review/session?kind=knowledge" }, "Start")),
      entry("Projects", "Project cards", project.length, startProjects, projectChoices.length ? select : null)),
    due.length ? h("section", { class: "section" }, h("h2", { text: "Due now" }),
      h("ul", { class: "card list queue-list" }, due.slice(0, 40).map((c) => queueRow(c, now)))) : null,
    upcoming.length ? h("section", { class: "section" }, h("h2", { text: "Coming up" }),
      h("ul", { class: "card list queue-list" }, upcoming.map((c) => queueRow(c, now)))) : null,
    !folded.length ? stateView({ title: "No review cards yet", text: "Cards you make on the Mac or the phone appear here." }) : null,
    reasons.size ? h("p", { class: "small muted", style: "margin-top:16px" },
      "Not offered now: " + [...reasons].map(([reason, n]) => `${n} ${reason}`).join(" · ") + ".") : null);
}

function queueRow(entry, now) {
  const when = entry.neverAnswered ? "New" : entry.dueAt <= now ? `Due ${formatRelative(entry.dueAt, now)}` : `${formatDay(entry.dueAt)} · ${formatRelative(entry.dueAt, now)}`;
  return h("li", {},
    h("a", { class: "list-item", href: `#/review/session?card=${encodeURIComponent(entry.id)}` },
      h("div", { class: "grow" },
        h("div", { class: "title", text: entry.question }),
        h("div", { class: "meta ellipsis", text: libraryData.displayName(entry.filename) + (entry.regions[0] ? ` · page ${entry.regions[0].page}` : "") })),
      entry.passageChanged ? h("span", { class: "chip warn" }, "Changed") : null,
      entry.kind === "project" ? h("span", { class: "chip warn" }, "Project") : null,
      h("span", { class: "small muted", style: "white-space:nowrap", text: when })));
}

// ---------- When to see it again ----------

function addDays(now, days) {
  const date = new Date(now);
  date.setDate(date.getDate() + days); // local calendar days keep the local time across DST
  return date.getTime();
}

function addMonths(now, months) {
  const date = new Date(now);
  const day = date.getDate();
  date.setDate(1);
  date.setMonth(date.getMonth() + months);
  const last = new Date(date.getFullYear(), date.getMonth() + 1, 0).getDate();
  date.setDate(Math.min(day, last)); // 31 Jan + 1 month = 28/29 Feb, as java.time does
  return date.getTime();
}

const PRESETS = [
  { id: "1d", label: "Tomorrow", due: (now) => addDays(now, 1), days: 1 },
  { id: "3d", label: "3 days", due: (now) => addDays(now, 3), days: 3 },
  { id: "1w", label: "1 week", due: (now) => addDays(now, 7), days: 7 },
  { id: "2w", label: "2 weeks", due: (now) => addDays(now, 14), days: 14 },
  { id: "1m", label: "1 month", due: (now) => addMonths(now, 1), days: 30 },
];

function localDateValue(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// ---------- A session ----------

class ReviewSession {
  constructor(container, query) {
    this.container = container;
    this.kind = query.get("kind") || null;
    this.projectId = query.get("project") || null;
    this.cardId = query.get("card") || null;
    this.single = !!this.cardId;
    this.done = new Set();
    this.answered = 0;
    this.viewer = null;
    this.viewerSha = "";
    this.alive = true;
    this.entry = null;
    this.revealed = false;
    this.choice = null;
    this.unmount = () => this.destroy();
    this.build();
    this.start();
  }

  build() {
    this.host = h("div", { class: "pdf-scroll" });
    this.status = h("div");
    this.host.append(this.status);
    this.panelInner = h("div", { class: "review-panel-inner" });
    this.panel = h("section", { class: "review-panel", "aria-label": "Review card", hidden: true }, this.panelInner);
    this.title = h("div", { class: "doc-title ellipsis" }, this.single ? "Review a card" : this.kind === "project" ? "Projects" : "Study");
    this.pageNo = h("span", { class: "pageno" });
    this.bar = h("div", { class: "viewer-bar" },
      h("a", { class: "btn small ghost", href: "#/review", title: "End the review", "aria-label": "End the review" }, "←"),
      this.title, this.pageNo);
    clear(this.container).append(h("div", { class: "review-shell" }, this.bar, this.host, this.panel));
    this.onKey = (event) => this.key(event);
    document.addEventListener("keydown", this.onKey);
  }

  destroy() {
    this.alive = false;
    document.removeEventListener("keydown", this.onKey);
    this.viewer?.destroy();
    this.viewer = null;
    document.title = "Thoughts";
  }

  stickyOffset() {
    const top = document.querySelector(".topbar")?.getBoundingClientRect().height || 0;
    return top + this.bar.getBoundingClientRect().height;
  }

  async start() {
    this.status.replaceChildren(stateView({ text: "Loading your cards…", loading: true }));
    try {
      await libraryData.load();
    } catch (error) {
      if (!libraryData.loaded) {
        this.status.replaceChildren(stateView({ title: "Cards did not load", text: describeError(error), error: true,
          action: h("a", { class: "btn", href: "#/review" }, "Back") }));
        return;
      }
    }
    if (!this.alive) return;
    this.initialCount = this.single ? 1 : this.queue().length;
    this.next();
  }

  queue() {
    const folded = foldNow();
    if (this.single) {
      const entry = folded.find((c) => c.id === this.cardId);
      return entry && !this.done.has(entry.id) ? [entry] : [];
    }
    return dueQueue(folded, { kind: this.kind, projectId: this.projectId }).filter((c) => !this.done.has(c.id));
  }

  async next() {
    const [entry] = this.queue();
    if (!entry) return this.finish();
    if (this.single && (entry.deleted || entry.retired)) {
      this.status.replaceChildren(stateView({ title: entry.deleted ? "This card was deleted" : "This card is retired",
        text: entry.question, action: h("a", { class: "btn", href: "#/review" }, "Back to Review") }));
      return;
    }
    this.entry = entry;
    this.revealed = false;
    this.choice = null;
    this.panel.hidden = true;
    try {
      await this.showPdf(entry);
    } catch (error) {
      if (!this.alive) return;
      this.status.replaceChildren(stateView({ title: "The card's PDF did not open", text: describeError(error), error: true,
        action: h("div", { class: "row" },
          h("button", { class: "btn", on: { click: () => this.next() } }, "Try again"),
          h("button", { class: "btn", on: { click: () => { this.done.add(entry.id); this.next(); } } }, "Skip this card")) }));
      return;
    }
    if (!this.alive || this.entry !== entry) return;
    this.cover();
    this.scrollToAnswer();
    this.renderPanel();
  }

  async showPdf(entry) {
    const sha = entry.pdfSha256;
    this.title.textContent = libraryData.displayName(entry.filename);
    document.title = `Review · ${this.title.textContent}`;
    if (this.viewer && this.viewerSha === sha) return;
    this.viewer?.destroy();
    this.viewer = null;
    const progress = h("p", { class: "small muted" });
    this.status.replaceChildren(stateView({ text: "Opening the PDF…", loading: true }), progress);
    const bytes = await pdfBytes(sha, (fraction) => { if (fraction !== null) progress.textContent = `${Math.round(fraction * 100)} %`; });
    if (!this.alive) return;
    this.status.replaceChildren();
    const viewer = new PdfViewer(this.host, {
      stickyOffset: () => this.stickyOffset(),
      onPageChange: (page) => { this.pageNo.textContent = `${page} / ${viewer.numPages}`; },
    });
    this.viewer = viewer;
    this.viewerSha = sha;
    await viewer.open(bytes);
  }

  masks() {
    const entry = this.entry;
    if (entry.wholeDocument) {
      return Array.from({ length: this.viewer.numPages }, (_, i) => ({
        page: i + 1, rect: [0, 0, 1, 1], kind: "mask", whole: true, label: "The answer is the whole document",
      }));
    }
    return entry.regions.map((region) => ({ page: region.page, rect: region.rect, kind: "mask" }));
  }

  cover() {
    this.viewer.setOverlays(this.masks());
  }

  uncover() {
    const entry = this.entry;
    this.viewer.setOverlays(entry.wholeDocument ? [] : entry.regions.map((r) => ({ page: r.page, rect: r.rect, kind: "area" })));
  }

  scrollToAnswer() {
    const first = this.entry.regions[0];
    const page = first ? first.page : 1;
    const fraction = first ? Math.max(0, first.rect[1] - 0.2) : 0;
    requestAnimationFrame(() => this.viewer?.scrollToPage(page, { fraction, behavior: "instant" }));
  }

  intervalChoices() {
    const project = this.entry.kind === "project";
    const presets = PRESETS.filter((p) => !project || p.days <= 7);
    let suggestedDays = this.entry.history.suggestedMs ? Math.max(1, Math.round(this.entry.history.suggestedMs / DAY)) : 14;
    if (project) suggestedDays = Math.min(suggestedDays, 7);
    const match = presets.find((p) => p.days === suggestedDays);
    const choices = presets.map((p) => ({ ...p }));
    if (!match) {
      const label = suggestedDays % 7 === 0 ? `${suggestedDays / 7} weeks` : `${suggestedDays} days`;
      choices.push({ id: "suggested", label, due: (now) => addDays(now, suggestedDays), days: suggestedDays });
      choices.sort((a, b) => a.days - b.days);
    }
    return { choices, suggested: match ? match.id : "suggested" };
  }

  /** The due time of the current choice, capped at 7 days for a project card (§6.2). */
  dueFor(now = Date.now()) {
    if (!this.choice) return null;
    let due = this.choice.custom != null ? this.choice.custom : this.choice.due(now);
    if (this.entry.kind === "project") due = Math.min(due, now + PROJECT_MAX_INTERVAL_MS);
    return due > now ? due : null;
  }

  renderPanel() {
    const entry = this.entry;
    const total = Math.max(this.initialCount || 0, this.answered + this.queue().length);
    const position = this.single ? null : `${Math.min(this.answered + 1, total)} of ${total}`;
    const pages = [...new Set(entry.regions.map((r) => r.page))];
    const meta = h("div", { class: "review-meta" },
      position ? h("span", { text: position }) : null,
      position ? h("span", { class: "faint", text: "·" }) : null,
      h("span", { class: "ellipsis", style: "max-width: 50vw", text: libraryData.displayName(entry.filename) }),
      pages.length ? h("span", { class: "faint", text: "·" }) : null,
      pages.length ? h("span", { text: (pages.length === 1 ? "page " : "pages ") + pages.join(", ") }) : null,
      entry.kind === "project" ? h("span", { class: "chip warn" }, "Project card") : null,
      entry.neverAnswered ? h("span", { class: "chip accent" }, "New") : null);
    const progress = this.single ? null : h("div", { class: "progress", "aria-hidden": "true" },
      h("div", { style: { width: `${total ? (this.answered / total) * 100 : 0}%` } }));
    const question = h("p", { class: "review-question", text: entry.question });
    const changed = entry.passageChanged ? h("p", { class: "notice warn", style: "padding:6px 10px" }, "Changed since you last saw it") : null;
    const end = h("a", { class: "btn ghost small", href: "#/review" }, this.single ? "Close" : "End");

    if (!this.revealed) {
      const reveal = h("button", { class: "btn primary", type: "button", on: { click: () => this.reveal() } }, "Reveal");
      fill(this.panelInner, progress, meta, changed, question,
        h("div", { class: "review-actions" }, end, h("div", { class: "row" }, h("span", { class: "small faint kbd-hint", text: "Space" }), reveal)));
      this.panel.hidden = false;
      reveal.focus({ preventScroll: true });
      return;
    }

    const { choices, suggested } = this.intervalChoices();
    if (!this.choice) this.choice = choices.find((c) => c.id === suggested) || choices[0];
    const project = entry.kind === "project";
    const now = Date.now();
    const dueText = h("span", { class: "due-text", "aria-live": "polite" });
    const nextBtn = h("button", { class: "btn primary", type: "button", on: { click: () => this.record() } }, "Next");
    const updateDue = () => {
      const due = this.dueFor();
      dueText.textContent = due ? `due ${formatDay(due)}, ${formatRelative(due)}` : "choose a future day";
      nextBtn.disabled = !due;
    };
    const buttons = choices.map((choice) => {
      const button = h("button", { class: "interval", type: "button", "aria-pressed": String(this.choice?.id === choice.id) },
        choice.label + (choice.id === suggested ? " ✓" : ""));
      button.title = choice.id === suggested ? "Suggested: twice the last interval" : "";
      button.addEventListener("click", () => {
        this.choice = choice;
        for (const b of buttons) b.setAttribute("aria-pressed", String(b === button));
        customButton.setAttribute("aria-pressed", "false");
        dateInput.hidden = true;
        updateDue();
      });
      return button;
    });
    const dateInput = h("input", { class: "input", type: "date", "aria-label": "Review again on", hidden: this.choice?.id !== "custom",
      min: localDateValue(addDays(now, 1)), max: project ? localDateValue(now + PROJECT_MAX_INTERVAL_MS) : localDateValue(addDays(now, 3650)) });
    if (this.choice?.id === "custom" && this.choice.custom) dateInput.value = localDateValue(this.choice.custom);
    const customButton = h("button", { class: "interval", type: "button", "aria-pressed": String(this.choice?.id === "custom") }, "Custom…");
    customButton.addEventListener("click", () => {
      for (const b of buttons) b.setAttribute("aria-pressed", "false");
      customButton.setAttribute("aria-pressed", "true");
      dateInput.hidden = false;
      if (!dateInput.value) dateInput.value = localDateValue(this.choice?.custom ?? this.dueFor() ?? addDays(Date.now(), 7));
      this.choice = { id: "custom", custom: this.customDue(dateInput.value) };
      dateInput.focus();
      updateDue();
    });
    dateInput.addEventListener("change", () => {
      this.choice = { id: "custom", custom: this.customDue(dateInput.value) };
      updateDue();
    });
    const hide = h("button", { class: "btn ghost small", type: "button", on: { click: () => this.hideAgain() } }, "Hide again");
    fill(this.panelInner, progress, meta, changed, question,
      h("p", { class: "small muted row wrap", style: "gap:4px 8px" },
        h("span", { text: project ? "See it again within a week" : "See it again" }), h("span", { class: "faint", text: "·" }), dueText),
      h("div", { class: "intervals" }, buttons, h("span", { class: "custom-interval" }, customButton, dateInput)),
      h("div", { class: "review-actions" },
        h("div", { class: "row" }, end, hide),
        nextBtn));
    updateDue();
    nextBtn.focus({ preventScroll: true });
  }

  /** A chosen day at the time of day it is now (as the phone's date choice does). */
  customDue(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || "");
    if (!match) return null;
    const now = new Date();
    return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]), now.getHours(), now.getMinutes(), now.getSeconds()).getTime();
  }

  reveal() {
    if (this.revealed || !this.entry) return;
    this.revealed = true;
    this.uncover();
    this.renderPanel();
  }

  hideAgain() {
    if (!this.revealed) return;
    this.revealed = false;
    this.cover();
    this.scrollToAnswer();
    this.renderPanel();
  }

  key(event) {
    if (!this.entry || this.panel.hidden) return;
    const target = event.target;
    if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT" || target.isContentEditable)) return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (!this.revealed && (event.key === " " || event.key === "Enter")) {
      event.preventDefault();
      this.reveal();
    }
  }

  /**
   * Next: the answer as the phone's ReviewStore.record writes it for its interval choice
   * (rating custom_interval with scheduled_due_at), queued durably, then the next card.
   */
  record() {
    const entry = this.entry;
    const reviewedAtMs = Date.now();
    const due = this.dueFor(reviewedAtMs);
    if (!entry || !due) return;
    const reviewedAt = new Date(reviewedAtMs).toISOString();
    const event = {
      schema_version: 3,
      event_id: uuid4(),
      card_id: entry.id,
      rating: "custom_interval",
      review_tags: [],
      review_entry: this.single ? "review_now" : "due_queue",
      review_version: { pdf_sha256: this.viewerSha, source_built: libraryData.sourceBuilt(entry.filename, entry.card) },
    };
    const passage = passageStamp(entry.card);
    if (passage) event.passage = passage;
    Object.assign(event, {
      scheduled_due_at: new Date(due).toISOString(),
      scheduler_version: 2,
      reviewed_at: reviewedAt,
      updated_at: reviewedAt,
      revision: 1,
      origin_id: session.deviceId || "thoughts-web",
    });
    const operation = {
      operation_id: uuid4(),
      entity_type: "review_event",
      entity_id: event.event_id,
      collection: "events",
      base_revision: null,
      client_timestamp: reviewedAt,
      payload: event,
    };
    libraryData.addLocalEvent(event);
    outbox.enqueue(operation).then((sent) => {
      if (!sent && this.alive) toast("Answer saved here; it uploads when the server can be reached.");
    });
    this.done.add(entry.id);
    this.answered++;
    if (this.single) { this.finish(due); return; }
    this.next();
  }

  finish(due = null) {
    this.entry = null;
    this.panel.hidden = true;
    this.viewer?.destroy();
    this.viewer = null;
    this.viewerSha = "";
    this.pageNo.textContent = "";
    this.title.textContent = this.single ? "Review a card" : this.kind === "project" ? "Projects" : "Study";
    document.title = "Thoughts";
    const text = this.single
      ? (due ? `Next review ${formatDay(due)} (${formatRelative(due)}).` : "")
      : this.answered ? `You reviewed ${this.answered} card${this.answered === 1 ? "" : "s"}.` : "No cards are due here.";
    this.status.replaceChildren(stateView({
      title: this.single ? (due ? "Answer saved" : "Nothing to review") : this.answered ? "All done" : "Nothing due",
      text,
      action: h("a", { class: "btn primary", href: "#/review" }, "Back to Review"),
    }));
    window.scrollTo({ top: 0 });
  }
}

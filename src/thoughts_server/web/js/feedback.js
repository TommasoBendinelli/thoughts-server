// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Document feedback on selected text (protocol/document-feedback.md): Like, Dislike and Comment… on a
// passage of a Library PDF, and pencil drawings on its pages (§10, pdf-draw.js). Records are
// `document_feedback` operations (collection "document-feedback") sent through the outbox, built as
// the phone's DocumentFeedback.create builds them; they are drawn on the PDF version they were made on.
//
// Like and Dislike save at once and open the feedback editor next to the passage (feedback-editor.js,
// as the Mac's): kind, star (§14), comment, pictures (§12), Delete, Change passage. Comment… opens
// the editor for a comment that is saved once it says something, and a click on a highlight opens it
// for that record. A question kept before stays one there; new questions are not offered.

import { capabilities, session } from "./api.js";
import { formatFull, h, toast, uuid4 } from "./dom.js";
import { closeEditor, openFeedbackEditor } from "./feedback-editor.js";
import {
  canStar, choiceOf, isStarred, nextWrite, remove as tombstoneOf, replacePassage, resolve as resolved, restore,
  samePassage, undoReplacement, withStar,
} from "./feedback-record.js";
import { libraryData } from "./library-data.js";
import { outbox } from "./outbox.js";

const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/** This browser's origin id in the records it writes. */
export const originId = () => session.deviceId || "thoughts-web";

/** Sends a feedback record (a new one: baseRevision null) through the outbox; live-view.js uses it too. */
export function enqueueFeedback(record, baseRevision) {
  return outbox.enqueue(feedbackOperation(record, baseRevision));
}

function feedbackOperation(record, baseRevision) {
  return {
    operation_id: uuid4(),
    entity_type: "document_feedback",
    entity_id: record.feedback_id,
    collection: "document-feedback",
    base_revision: baseRevision,
    client_timestamp: record.updated_at,
    payload: record,
  };
}

/** Keeps `record` here at once and sends it; returns it. The editor's `write`. */
export function saveFeedback(record, baseRevision) {
  libraryData.putLocalFeedback(record);
  enqueueFeedback(record, baseRevision);
  return record;
}

/** Delete or restore the supplied records together, preserving drawings, anchors and IDs. */
export function setFeedbackDeleted(records, deleted) {
  const now = Date.now();
  const updates = records.map((record) => (deleted ? tombstoneOf(record, originId(), now) : restore(record, originId(), now)));
  outbox.enqueueMany(updates.map((record) => feedbackOperation(record, record.revision - 1)));
  libraryData.putLocalFeedbackBatch(updates);
  return updates;
}

let undoNotice = null;
/** "<text> Undo" for 5 s (§5.2); Undo runs `undo`. */
export function undoToast(text, undo) {
  undoNotice?.remove();
  const notice = toast([`${text} `, h("button", { type: "button", class: "feedback-undo", on: { click: () => {
    notice.remove();
    undo();
  } } }, "Undo")], "", 5000);
  undoNotice = notice;
  return notice;
}

/** Deletes one record, with Undo. */
export function deleteFeedback(record, after = () => {}) {
  const [tombstone] = setFeedbackDeleted([record], true);
  after();
  undoToast("Deleted.", () => { setFeedbackDeleted([tombstone], false); after(); });
}

/** Resolves a question or a comment (§9), or opens it again. */
export function resolveFeedback(record, resolve, after = () => {}) {
  saveFeedback(resolved(record, resolve, originId()), record.revision || 1);
  after();
  toast(resolve ? "Resolved" : "Open again");
}

export function attachFeedback({ viewer, filename, documentId, pdfSha256, sourceBuilt, redraw }) {
  let enabled = false;
  let kinds = false;
  let drawings = false;
  let pictures = false;
  let bar = null;
  let popover = null;
  let destroyed = false;
  let changing = null; // Change passage: {record, selection, banner}
  const usable = !!documentId && UUID4.test(documentId);

  const ready = capabilities().then((caps) => {
    enabled = usable && caps.has("document_feedback_v1");
    kinds = enabled && caps.has("document_feedback_kinds_v1");
    drawings = kinds && caps.has("document_feedback_drawing_v1");
    pictures = enabled && caps.has("document_feedback_pictures_v1");
  }, () => {});

  const hideBar = () => { bar?.remove(); bar = null; };
  const closePopover = () => { popover?.remove(); popover = null; };
  const stamp = () => ({ pdf_sha256: pdfSha256, source_built: !!sourceBuilt });

  function anchorOf(selection) {
    return {
      version: 1,
      quote: { exact: selection.text.slice(0, 4000), prefix: selection.prefix || "", suffix: selection.suffix || "" },
      pdf: { document_id: documentId, pdf_sha256: pdfSha256, regions: selection.regions },
    };
  }

  function newRecord({ polarity, kind = null, comment = "", anchor }) {
    const now = new Date().toISOString();
    const origin = originId();
    const record = {
      schema_version: 1,
      feedback_id: uuid4(),
      polarity,
      comment: comment.trim(),
      anchor,
      revision: 1,
      created_at: now,
      updated_at: now,
      created_origin_id: origin,
      origin_id: origin,
      deleted: false,
    };
    if (kind) record.kind = kind;
    record.review_version = stamp();
    return record;
  }

  /** The passage of `record` on the screen: the bounds of its regions, or null when none is shown. */
  function passageRect(record) {
    let box = null;
    for (const region of record.anchor?.pdf?.regions || []) {
      const page = viewer.pages[region.page - 1];
      if (!page || !Array.isArray(region.rect)) continue;
      const r = page.el.getBoundingClientRect();
      const [left, top, right, bottom] = region.rect;
      const rect = { left: r.left + left * r.width, top: r.top + top * r.height, right: r.left + right * r.width, bottom: r.top + bottom * r.height };
      box = box ? { left: Math.min(box.left, rect.left), top: Math.min(box.top, rect.top),
        right: Math.max(box.right, rect.right), bottom: Math.max(box.bottom, rect.bottom) } : rect;
    }
    return box;
  }

  function edit(record, { isNew = false, at = null } = {}) {
    closePopover();
    hideBar();
    openFeedbackEditor({
      record, isNew, at: at || passageRect(record), pictures, origin: originId,
      write: (next, base) => { saveFeedback(next, base); redraw(); return next; },
      remove: (current) => deleteFeedback(current, redraw),
      resolve: (current, resolve) => resolveFeedback(current, resolve, redraw),
      changePassage: (current) => startPassageChange(current),
    });
  }

  // Like and Dislike: saved at once, then the editor for a comment, a star or another kind.
  function quick(selection, polarity) {
    const record = saveFeedback(newRecord({ polarity, anchor: anchorOf(selection) }), null);
    document.getSelection()?.removeAllRanges();
    hideBar();
    redraw();
    edit(record);
  }

  // Comment…: saved once it says something (kind "other", §9; never starred, §14).
  function comment(selection) {
    const record = newRecord({ polarity: "neutral", kind: "other", anchor: anchorOf(selection) });
    const at = passageRect(record);
    document.getSelection()?.removeAllRanges();
    edit(record, { isNew: true, at });
  }

  /** Saves pdf-draw.js drawings, [{page, strokes}] (one record each, §10); `comment` goes with the first. */
  function saveDrawings(list, comment = "") {
    if (!drawings) throw new Error("This server does not keep drawings yet.");
    const records = list.map(({ page, strokes }, index) => {
      const record = newRecord({
        polarity: "neutral", kind: "drawing", comment: index === 0 ? comment : "",
        anchor: { version: 1, quote: { exact: "Drawing", prefix: "", suffix: "" },
          pdf: { document_id: documentId, pdf_sha256: pdfSha256, regions: [{ page, rect: [0, 0, 1, 1] }] } },
      });
      record.view = "pdf";
      record.drawing = { strokes };
      return record;
    });
    libraryData.putLocalFeedbackBatch(records);
    outbox.enqueueMany(records.map((record) => feedbackOperation(record, null)));
    redraw();
    const pages = new Set(list.map((d) => d.page)).size;
    toast(pages === 1 ? "Drawing saved" : `Drawings saved on ${pages} pages`);
  }

  // ---------- Change passage: the user selects the new passage, then Save passage ----------

  function startPassageChange(record) {
    endPassageChange();
    const keep = (button) => {
      // The selection stays while these are pressed.
      button.addEventListener("pointerdown", (event) => event.preventDefault());
      button.addEventListener("mousedown", (event) => event.preventDefault());
      return button;
    };
    const banner = h("div", { class: "passage-banner", role: "region", "aria-label": "Change passage" },
      h("span", { text: "Select the new passage" }),
      keep(h("button", { type: "button", class: "btn small primary", on: { click: savePassageChange } }, "Save passage")),
      keep(h("button", { type: "button", class: "btn small ghost", on: { click: endPassageChange } }, "Cancel")));
    changing = { record, selection: null, banner };
    document.body.append(banner);
    document.addEventListener("keydown", onPassageKey);
    redraw();
  }

  function onPassageKey(event) {
    if (event.key === "Escape" && !document.querySelector("dialog[open]")) { event.preventDefault(); endPassageChange(); }
  }

  function endPassageChange() {
    if (!changing) return;
    changing.banner.remove();
    changing = null;
    document.removeEventListener("keydown", onPassageKey);
    if (!destroyed) redraw();
  }

  function savePassageChange() {
    if (!changing) return;
    const selection = viewer.selectionInfo() || changing.selection;
    if (!selection) { toast("Select a passage of this PDF.", "error"); return; }
    const id = changing.record.feedback_id;
    const current = libraryData.feedback.find((record) => record.feedback_id === id) || changing.record;
    const anchor = anchorOf(selection);
    document.getSelection()?.removeAllRanges();
    if (samePassage(current, anchor)) { endPassageChange(); return; }
    let replacement;
    try {
      replacement = replacePassage(current, anchor, { feedbackId: uuid4(), origin: originId(), stamp: stamp() });
    } catch (error) {
      toast(error.message, "error");
      endPassageChange();
      return;
    }
    libraryData.putLocalFeedbackBatch([replacement.created, replacement.tombstone]);
    outbox.enqueueMany([feedbackOperation(replacement.created, null), feedbackOperation(replacement.tombstone, replacement.tombstone.revision - 1)]);
    endPassageChange();
    undoToast("Passage changed.", () => {
      const undo = undoReplacement(replacement, originId());
      libraryData.putLocalFeedbackBatch(undo);
      outbox.enqueueMany(undo.map((record) => feedbackOperation(record, record.revision - 1)));
      redraw();
    });
  }

  // ---------- the selection bar ----------

  function onSelection(selection) {
    if (destroyed) return;
    if (changing) { if (selection) changing.selection = selection; hideBar(); return; }
    if (!selection || !enabled) { hideBar(); return; }
    const page = viewer.pages[selection.page - 1];
    if (!page) { hideBar(); return; }
    hideBar();
    closePopover();
    const box = page.el.getBoundingClientRect();
    const keep = (button) => { button.addEventListener("pointerdown", (event) => event.preventDefault()); button.addEventListener("mousedown", (event) => event.preventDefault()); return button; };
    const action = (label, fn, cls = "") => keep(h("button", { class: "btn small " + cls, type: "button", on: { click: fn } }, label));
    bar = h("div", { class: "selection-bar", role: "toolbar", "aria-label": "Comment on the selection" },
      action("Like", () => quick(selection, "positive")),
      action("Dislike", () => quick(selection, "negative")),
      kinds ? action("Comment…", () => comment(selection)) : null);
    bar.style.position = "absolute";
    page.el.append(bar);
    const top = selection.rect.top - box.top - bar.offsetHeight - 8;
    const below = selection.rect.bottom - box.top + 8;
    const left = Math.max(4, Math.min(box.width - bar.offsetWidth - 4, selection.rect.left - box.left + selection.rect.width / 2 - bar.offsetWidth / 2));
    bar.style.left = `${left}px`;
    bar.style.top = `${top >= 0 ? top : below}px`;
  }

  // ---------- a drawing's card (§10): its comment, star and Delete ----------

  function star(record, starred) {
    const next = withStar(nextWrite(record, originId()), starred);
    saveFeedback(next, record.revision || 1);
    closePopover();
    redraw();
    toast(starred ? "Starred for the Mental Model" : "Star removed");
  }

  function showDrawing(record, anchor) {
    closePopover();
    closeEditor();
    hideBar();
    const mine = record.created_origin_id === session.deviceId;
    popover = h("div", { class: "menu", role: "dialog", "aria-label": "Drawing", style: { maxWidth: "360px" } },
      h("div", { class: "menu-head" },
        h("span", { class: "chip accent", text: "Drawing" }),
        record.comment ? h("p", { class: "pre", style: "margin-top:8px", text: record.comment }) : null,
        h("p", { class: "small faint", style: "margin-top:6px",
          text: formatFull(Date.parse(record.created_at)) + (mine ? " · from this browser" : record.created_origin_id ? ` · ${record.created_origin_id}` : "") })),
      canStar(record) ? h("button", { type: "button", title: "Starred feedback is used for your Mental Model", on: { click: () => star(record, !isStarred(record)) } },
        isStarred(record) ? "★ Starred for the Mental Model · Remove star" : "☆ Star for the Mental Model") : null,
      h("button", { type: "button", class: "danger", style: "color:var(--danger)", on: { click: () => { closePopover(); deleteFeedback(record, redraw); } } }, "Delete"));
    document.body.append(popover);
    const rect = anchor.getBoundingClientRect();
    popover.style.left = `${Math.max(16, Math.min(window.innerWidth - popover.offsetWidth - 16, rect.left))}px`;
    const below = rect.bottom + 8;
    popover.style.top = `${below + popover.offsetHeight > window.innerHeight ? Math.max(8, rect.top - popover.offsetHeight - 8) : below}px`;
    const away = (event) => {
      if (popover && !popover.contains(event.target)) { closePopover(); document.removeEventListener("pointerdown", away, true); }
    };
    setTimeout(() => document.addEventListener("pointerdown", away, true));
    window.addEventListener("scroll", closePopover, { once: true, passive: true });
  }

  /** The feedback drawn on the PDF `sha`: records made on exactly this version (no relocation yet). */
  function overlays(sha) {
    if (!usable) return [];
    const out = [];
    for (const record of libraryData.feedback) {
      const pdf = record.anchor?.pdf;
      if (record.deleted || !pdf || pdf.document_id !== documentId || (pdf.pdf_sha256 || "").toLowerCase() !== sha) continue;
      if (record.view && record.view !== "pdf") continue;
      // The one whose passage is being changed is not drawn meanwhile.
      if (changing && record.feedback_id === changing.record.feedback_id) continue;
      const choice = choiceOf(record);
      if (choice === "drawing") {
        if (!Array.isArray(record.drawing?.strokes)) continue;
        // On the page its one region names; the strokes say where on it (§10).
        const page = pdf.regions?.[0]?.page;
        if (Number.isInteger(page)) {
          out.push({ page, strokes: record.drawing.strokes, title: record.comment || "Drawing",
            onClick: (_overlay, el) => showDrawing(record, el) });
        }
        continue;
      }
      // Text boxes are not drawn here; a resolved question or comment is done (§9).
      if (!choice || choice === "text" || ((choice === "question" || choice === "other") && record.resolved_at)) continue;
      const kind = choice === "like" || choice === "dislike" ? choice : "question";
      for (const region of pdf.regions || []) {
        if (!Array.isArray(region.rect) || region.rect.length !== 4) continue;
        out.push({ page: region.page, rect: region.rect, kind: `${kind} feedback`, title: record.comment || record.anchor?.quote?.exact,
          onClick: (_overlay, el) => {
            // The record as it is now: the editor may have changed it since the overlay was drawn.
            const now = libraryData.feedback.find((f) => f.feedback_id === record.feedback_id) || record;
            edit(now, { at: passageRect(now) || el.getBoundingClientRect() });
          } });
      }
    }
    return out;
  }

  return {
    overlays,
    onSelection,
    /** Resolves once the server's capabilities are known: whether drawings can be saved here. */
    canDraw: () => ready.then(() => drawings),
    saveDrawings,
    /** Closes the editor (saving it), a drawing's card and Change passage: drawing starts. */
    stop() { closeEditor(); closePopover(); hideBar(); endPassageChange(); },
    destroy() { closeEditor(); destroyed = true; hideBar(); closePopover(); endPassageChange(); },
    filename,
  };
}

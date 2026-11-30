// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Document feedback on selected text (protocol/document-feedback.md): Like, Dislike and Question on
// a passage of a Library PDF. Records are `document_feedback` operations (collection
// "document-feedback") sent through the outbox, built as the phone's DocumentFeedback.create
// builds them; they are drawn on the PDF version they were made on. A star (§14) means "use this
// for the Mental Model"; a comment (kind "other") never has one.

import { capabilities, session } from "./api.js";
import { formatFull, h, openDialog, parseTime, toast, uuid4 } from "./dom.js";
import { libraryData } from "./library-data.js";
import { outbox } from "./outbox.js";

const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const KIND_LABEL = { positive: "Liked", negative: "Disliked", question: "Question", other: "Comment" };

function kindOf(record) {
  if (record.polarity === "positive") return "like";
  if (record.polarity === "negative") return "dislike";
  if (record.kind === "question" || record.kind === "other") return "question";
  return null; // drawings and text boxes are not drawn here
}

function upload(record, baseRevision) {
  return outbox.enqueue({
    operation_id: uuid4(),
    entity_type: "document_feedback",
    entity_id: record.feedback_id,
    collection: "document-feedback",
    base_revision: baseRevision,
    client_timestamp: record.updated_at,
    payload: record,
  });
}

const timestamp = () => new Date().toISOString();
const canStar = (record) => record.kind !== "other";
const isStarred = (record) => canStar(record) && record.starred === true;

export function attachFeedback({ viewer, filename, documentId, pdfSha256, sourceBuilt, redraw }) {
  let enabled = false;
  let questions = false;
  let bar = null;
  let popover = null;
  let destroyed = false;
  const usable = !!documentId && UUID4.test(documentId);

  capabilities().then((caps) => {
    enabled = usable && caps.has("document_feedback_v1");
    questions = enabled && caps.has("document_feedback_kinds_v1");
  });

  const hideBar = () => { bar?.remove(); bar = null; };
  const closePopover = () => { popover?.remove(); popover = null; };

  function create(selection, polarity, kind = null, comment = "", starred = false) {
    const now = timestamp();
    const origin = session.deviceId || "thoughts-web";
    const record = {
      schema_version: 1,
      feedback_id: uuid4(),
      polarity,
      comment: comment.trim(),
      anchor: {
        version: 1,
        quote: { exact: selection.text.slice(0, 4000), prefix: selection.prefix || "", suffix: selection.suffix || "" },
        pdf: { document_id: documentId, pdf_sha256: pdfSha256, regions: selection.regions },
      },
      revision: 1,
      created_at: now,
      updated_at: now,
      created_origin_id: origin,
      origin_id: origin,
      deleted: false,
    };
    if (kind) record.kind = kind;
    if (starred && kind !== "other") record.starred = true;
    record.review_version = { pdf_sha256: pdfSha256, source_built: !!sourceBuilt };
    libraryData.putLocalFeedback(record);
    upload(record, null);
    document.getSelection()?.removeAllRanges();
    hideBar();
    redraw();
    toast(polarity === "positive" ? "Liked" : polarity === "negative" ? "Disliked" : "Question saved");
  }

  function remove(record) {
    const now = timestamp();
    const tombstone = { ...record, revision: (record.revision || 1) + 1, updated_at: now, origin_id: session.deviceId || "thoughts-web",
      deleted: true, deleted_at: now };
    libraryData.putLocalFeedback(tombstone);
    upload(tombstone, record.revision || 1);
    closePopover();
    redraw();
    toast("Deleted");
  }

  function resolve(record) {
    const now = timestamp();
    const next = { ...record, revision: (record.revision || 1) + 1, updated_at: now, origin_id: session.deviceId || "thoughts-web", resolved_at: now };
    libraryData.putLocalFeedback(next);
    upload(next, record.revision || 1);
    closePopover();
    redraw();
    toast("Marked as answered");
  }

  function star(record, starred) {
    const now = timestamp();
    const next = { ...record, revision: (record.revision || 1) + 1, updated_at: now, origin_id: session.deviceId || "thoughts-web" };
    if (starred) next.starred = true;
    else delete next.starred;
    libraryData.putLocalFeedback(next);
    upload(next, record.revision || 1);
    closePopover();
    redraw();
    toast(starred ? "Starred for the Mental Model" : "Star removed");
  }

  async function ask(selection) {
    const answer = await openDialog((close) => {
      const area = h("textarea", { class: "textarea", rows: 4, maxlength: 4000, placeholder: "Your question about this passage", autofocus: true });
      // Off for new feedback (document-feedback.md 14).
      const starBox = h("input", { type: "checkbox" });
      const save = h("button", { class: "btn primary", type: "submit" }, "Save question");
      const finish = () => close({ text: area.value, starred: starBox.checked });
      const form = h("form", { class: "dialog-body" },
        h("h2", { text: "Question" }),
        h("blockquote", { class: "small muted", style: "margin:0;padding-left:10px;border-left:3px solid var(--border)", text: selection.text.slice(0, 400) }),
        area,
        h("label", { class: "small", title: "Starred feedback is used for your Mental Model" }, starBox, " ★ Use for the Mental Model"),
        h("div", { class: "dialog-actions" }, h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"), save));
      form.addEventListener("submit", (event) => { event.preventDefault(); finish(); });
      area.addEventListener("keydown", (event) => { if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); finish(); } });
      return form;
    });
    if (answer && answer.text !== undefined) create(selection, "neutral", "question", answer.text, answer.starred);
  }

  function onSelection(selection) {
    if (destroyed) return;
    if (!selection || !enabled) { hideBar(); return; }
    const page = viewer.pages[selection.page - 1];
    if (!page) { hideBar(); return; }
    hideBar();
    closePopover();
    const box = page.el.getBoundingClientRect();
    const keep = (button) => { button.addEventListener("pointerdown", (event) => event.preventDefault()); button.addEventListener("mousedown", (event) => event.preventDefault()); return button; };
    const action = (label, fn, cls = "") => keep(h("button", { class: "btn small " + cls, type: "button", on: { click: fn } }, label));
    bar = h("div", { class: "selection-bar", role: "toolbar", "aria-label": "Comment on the selection" },
      action("Like", () => create(selection, "positive")),
      action("Dislike", () => create(selection, "negative")),
      questions ? action("Question", () => { hideBar(); ask(selection); }) : null);
    bar.style.position = "absolute";
    page.el.append(bar);
    const top = selection.rect.top - box.top - bar.offsetHeight - 8;
    const below = selection.rect.bottom - box.top + 8;
    const left = Math.max(4, Math.min(box.width - bar.offsetWidth - 4, selection.rect.left - box.left + selection.rect.width / 2 - bar.offsetWidth / 2));
    bar.style.left = `${left}px`;
    bar.style.top = `${top >= 0 ? top : below}px`;
  }

  function showRecord(record, anchor) {
    closePopover();
    hideBar();
    const kind = kindOf(record);
    const label = record.polarity === "neutral" ? KIND_LABEL[record.kind] : KIND_LABEL[record.polarity];
    const mine = record.created_origin_id === session.deviceId;
    popover = h("div", { class: "menu", role: "dialog", "aria-label": label, style: { maxWidth: "360px" } },
      h("div", { class: "menu-head" },
        h("span", { class: `chip ${kind === "like" ? "ok" : kind === "dislike" ? "danger" : "warn"}`, text: label }),
        h("p", { class: "small", style: "margin-top:8px", text: `“${record.anchor?.quote?.exact || ""}”` }),
        record.comment ? h("p", { class: "pre", style: "margin-top:8px", text: record.comment }) : null,
        h("p", { class: "small faint", style: "margin-top:6px",
          text: formatFull(parseTime(record.created_at)) + (mine ? " · from this browser" : record.created_origin_id ? ` · ${record.created_origin_id}` : "") })),
      canStar(record) ? h("button", { type: "button", title: "Starred feedback is used for your Mental Model", on: { click: () => star(record, !isStarred(record)) } },
        isStarred(record) ? "★ Starred for the Mental Model · Remove star" : "☆ Star for the Mental Model") : null,
      kind === "question" ? h("button", { type: "button", on: { click: () => resolve(record) } }, "Mark as answered") : null,
      h("button", { type: "button", class: "danger", style: "color:var(--danger)", on: { click: () => remove(record) } }, "Delete"));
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
      const kind = kindOf(record);
      if (!kind || (kind === "question" && record.resolved_at)) continue;
      for (const region of pdf.regions || []) {
        if (!Array.isArray(region.rect) || region.rect.length !== 4) continue;
        out.push({ page: region.page, rect: region.rect, kind: `${kind} feedback`, title: record.comment || record.anchor?.quote?.exact,
          onClick: (_overlay, el) => showRecord(record, el) });
      }
    }
    return out;
  }

  return {
    overlays,
    onSelection,
    destroy() { destroyed = true; hideBar(); closePopover(); },
    filename,
  };
}

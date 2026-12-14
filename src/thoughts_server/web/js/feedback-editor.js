// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The feedback editor: the popover that opens next to a passage after Like or Dislike, from Comment…,
// or on a click on a highlight, as the Mac's ReviewFeedbackEditor: the passage, Like / Dislike /
// Comment (Question only for a question kept before), the star (§14), "Your comment", the pictures
// (§12), when it was made, Delete, Resolve and Change passage.
//
// Nothing written is thrown away: there is no Cancel. The draft is saved when the editor closes (a
// click elsewhere, Esc, ⌘/Ctrl+Enter, another editor), when the focus leaves it, and when the page is
// hidden; a kind, the star and a picture are saved when they are chosen. A question or a comment is
// its text or its pictures, so one left empty is not saved.

import { getBlob, request } from "./api.js";
import { formatFull, h, openDialog, parseTime } from "./dom.js";
import {
  MAX_PICTURES, PICTURE_SIDE, applyDraft, canResolve, draftOf, editFromDraft, isPageMark, worthKeeping,
} from "./feedback-record.js";

const CHOICES = [
  ["like", "Like"],
  ["dislike", "Dislike"],
  ["question", "Question"],
  ["other", "Comment"],
];

let current = null;

/** Whether an editor is open (live-view.js leaves Esc to it). */
export const editorOpen = () => !!current;

/** Closes the open editor, saving what it holds. */
export function closeEditor() {
  current?.close();
}

/**
 * Opens the editor of `record` next to `at` (a client rect of the passage).
 *
 * - `isNew`: `record` is not saved yet (Comment…): it is saved, as revision 1, once it holds something.
 * - `fixed`: stays where it opened on the screen (over a live page); otherwise it scrolls with the page.
 * - `pictures`: the server keeps pictures (document_feedback_pictures_v1).
 * - `write(next, baseRevision)` saves a record (`baseRevision` null for a new one) and returns it.
 * - `remove(record)`, `resolve(record, resolved)`, `changePassage(record)`: the buttons, after the draft is saved.
 * - `origin()`: this device's origin id.
 */
export function openFeedbackEditor({ record, isNew = false, at, fixed = false, pictures = false, origin,
  write, remove, resolve = null, changePassage = null, onClose = null, intoFrame = null }) {
  closeEditor();
  let saved = isNew ? null : record; // the record as last written
  let draft = draftOf(record);
  let closed = false;
  const objectUrls = [];

  // ----- the passage -----
  const quote = isPageMark(record) ? null
    : h("p", { class: "fe-quote", title: (record.anchor?.quote?.exact || "").replace(/\s+/g, " ") },
      `“${(record.anchor?.quote?.exact || "").replace(/\s+/g, " ").trim()}”`);

  // ----- the kinds and the star -----
  // Question only for a question kept before, so it stays one; new questions are not offered.
  const offered = CHOICES.filter(([choice]) => choice !== "question" || record.kind === "question");
  const kindButtons = new Map(offered.map(([choice, label]) => [choice,
    h("button", { type: "button", class: `fe-kind ${choice}`, "aria-pressed": "false", on: { click: () => choose(choice) } }, label)]));
  const star = h("button", { type: "button", class: "fe-star", on: { click: () => { draft.starred = !draft.starred; show(); save(); } } });
  const kinds = h("div", { class: "fe-kinds", role: "group", "aria-label": "Kind of feedback" },
    isPageMark(record) ? null : [...kindButtons.values()], h("span", { class: "grow" }), star);

  // ----- the comment -----
  const comment = h("textarea", { class: "textarea fe-comment", rows: 4, maxlength: 4000, "aria-label": "Your comment",
    placeholder: "Your comment", value: draft.comment });
  comment.addEventListener("input", () => { draft.comment = comment.value; });
  comment.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); close(); }
  });

  // ----- pictures (§12) -----
  const message = h("p", { class: "small fe-message", role: "status", hidden: true });
  const pictureRow = pictures && record.kind !== "drawing" ? h("div", { class: "fe-pictures" }) : null;
  const fileInput = h("input", { type: "file", accept: "image/png,image/jpeg,image/gif,image/webp,image/bmp,image/*", multiple: true, hidden: true });
  let choosing = false;
  fileInput.addEventListener("change", () => { choosing = false; addFiles([...fileInput.files]); fileInput.value = ""; });
  fileInput.addEventListener("cancel", () => { choosing = false; });

  // ----- when, and the buttons -----
  const dates = isNew ? null : h("p", { class: "small faint fe-dates", text: datesText(record) });
  const resolveButton = !isNew && resolve && canResolve(record)
    ? h("button", { type: "button", class: "btn small", on: { click: () => act(() => resolve(saved, !saved.resolved_at)) } },
      record.resolved_at ? "Reopen" : "Resolve") : null;
  const passageButton = !isNew && changePassage && !isPageMark(record)
    ? h("button", { type: "button", class: "btn small", on: { click: () => act(() => changePassage(saved)) } }, "Change passage") : null;
  const actions = isNew ? null : h("div", { class: "fe-actions" },
    h("button", { type: "button", class: "btn small danger", on: { click: () => act(() => remove(saved), false) } }, "Delete"),
    resolveButton, passageButton);

  const element = h("div", { class: `menu feedback-editor${fixed ? "" : " in-page"}`, role: "dialog", "aria-label": "Feedback" },
    quote, kinds, comment, pictureRow, fileInput, message, dates, actions);

  function show() {
    for (const [choice, button] of kindButtons) {
      const on = choice === draft.choice;
      button.setAttribute("aria-pressed", String(on));
      button.classList.toggle("on", on);
    }
    // A comment never goes to agents: no star (§14).
    star.hidden = draft.choice === "other";
    star.textContent = draft.starred ? "★" : "☆";
    star.classList.toggle("on", draft.starred);
    star.setAttribute("aria-pressed", String(draft.starred));
    star.title = draft.starred ? "Starred: used for the Mental Model. Click to remove the star." : "Star: use this for the Mental Model";
    star.setAttribute("aria-label", "Use for the Mental Model");
    if (pictureRow) showPictures();
  }

  function choose(choice) {
    draft.choice = choice;
    if (choice === "other") draft.starred = false;
    show();
    save();
    comment.focus();
  }

  /** Writes the draft if it changed and is something to keep; returns the record as it stands. */
  function save() {
    draft.comment = comment.value;
    if (!saved) {
      const next = applyDraft(record, draft);
      if (!worthKeeping(next, true)) return null;
      saved = write(next, null);
      return saved;
    }
    const next = editFromDraft(saved, draft, origin());
    if (next) saved = write(next, saved.revision || 1);
    return saved;
  }

  /** A button's action, with the draft saved first; `keep` false: the action replaces the record (Delete). */
  function act(fn, keep = true) {
    if (keep) save();
    finish();
    if (saved) fn();
  }

  function close() {
    if (closed) return;
    save();
    finish();
  }

  function finish() {
    if (closed) return;
    closed = true;
    element.remove();
    document.removeEventListener("pointerdown", away, true);
    document.removeEventListener("keydown", onKey);
    window.removeEventListener("blur", onBlur);
    window.removeEventListener("pagehide", saveNow);
    document.removeEventListener("visibilitychange", onHidden);
    for (const url of objectUrls) URL.revokeObjectURL(url);
    if (current?.element === element) current = null;
    onClose?.();
  }

  // ----- pictures -----
  function showPictures() {
    const thumbs = draft.pictures.map((picture) => {
      const img = h("img", { alt: "", class: "fe-thumb-img" });
      const thumb = h("button", { type: "button", class: "fe-thumb", title: "Open the picture", on: { click: () => openPicture(picture) } }, img);
      thumbnail(picture).then((url) => { if (url) img.src = url; else thumb.classList.add("missing"); });
      const drop = h("button", { type: "button", class: "fe-thumb-remove", title: "Remove the picture", "aria-label": "Remove the picture",
        on: { click: () => { draft.pictures = draft.pictures.filter((p) => p.object_sha256 !== picture.object_sha256); message.hidden = true; show(); save(); } } }, "×");
      return h("span", { class: "fe-thumb-wrap" }, thumb, drop);
    });
    const add = draft.pictures.length < MAX_PICTURES
      ? h("button", { type: "button", class: "btn small ghost fe-add-picture",
        title: "Add a picture to this comment. You can also paste one or drop one here.",
        on: { click: () => { choosing = true; fileInput.click(); } } }, "Add Picture…") : null;
    pictureRow.replaceChildren(...thumbs, add);
  }

  const thumbnails = new Map();
  function thumbnail(picture) {
    if (!thumbnails.has(picture.object_sha256)) {
      thumbnails.set(picture.object_sha256, getBlob(`/v1/objects/${picture.object_sha256}`).then((blob) => {
        const url = URL.createObjectURL(blob);
        objectUrls.push(url);
        return url;
      }, () => null));
    }
    return thumbnails.get(picture.object_sha256);
  }

  async function openPicture(picture) {
    const url = await thumbnail(picture);
    if (!url) return;
    openDialog((closeDialog) => h("div", { class: "dialog-body fe-picture-dialog" },
      h("img", { src: url, alt: "Picture of this comment" }),
      h("div", { class: "dialog-actions" }, h("button", { class: "btn", type: "button", autofocus: true, on: { click: () => closeDialog(null) } }, "Close"))));
  }

  async function addFiles(files) {
    const problems = [];
    for (const file of files) {
      if (draft.pictures.length >= MAX_PICTURES) { problems.push(`A comment holds at most ${MAX_PICTURES} pictures.`); break; }
      try {
        const picture = await uploadPicture(file);
        if (closed) return;
        if (!draft.pictures.some((p) => p.object_sha256 === picture.object_sha256)) draft.pictures = [...draft.pictures, picture];
      } catch (error) {
        problems.push(error.message || `${file.name || "The picture"} could not be added.`);
      }
    }
    if (closed) return;
    message.textContent = [...new Set(problems)].join("\n");
    message.hidden = !problems.length;
    show();
    save();
  }

  // ⌘V / Ctrl+V of a picture, and a picture dropped on the editor.
  if (pictureRow) {
    comment.addEventListener("paste", (event) => {
      const files = [...(event.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
      if (!files.length) return;
      event.preventDefault();
      addFiles(files);
    });
    element.addEventListener("dragover", (event) => {
      if ([...(event.dataTransfer?.items || [])].some((item) => item.kind === "file")) event.preventDefault();
    });
    element.addEventListener("drop", (event) => {
      const files = [...(event.dataTransfer?.files || [])].filter((f) => f.type.startsWith("image/"));
      if (!files.length) return;
      event.preventDefault();
      addFiles(files);
    });
  }

  // ----- closing -----
  // A picture opened from the editor is a dialog over it: clicks there keep the editor.
  const away = (event) => { if (!element.contains(event.target) && !event.target.closest?.("dialog")) close(); };
  const onKey = (event) => { if (event.key === "Escape" && !document.querySelector("dialog[open]")) { event.preventDefault(); close(); } };
  const saveNow = () => { if (!closed) save(); };
  const onHidden = () => { if (document.visibilityState === "hidden") saveNow(); };
  // Another app or window, the file chooser, or a click into a live page's frame (which this
  // document never sees): saved, and closed for the frame.
  const onBlur = () => {
    if (choosing) return;
    saveNow();
    if (intoFrame) setTimeout(() => { if (document.activeElement === intoFrame) close(); });
  };
  element.addEventListener("focusout", (event) => {
    if (!closed && event.relatedTarget && !element.contains(event.relatedTarget)) save();
  });

  show();
  document.body.append(element);
  place(element, at, fixed);
  setTimeout(() => {
    if (closed) return;
    document.addEventListener("pointerdown", away, true);
    document.addEventListener("keydown", onKey);
    window.addEventListener("blur", onBlur);
  });
  window.addEventListener("pagehide", saveNow);
  document.addEventListener("visibilitychange", onHidden);
  comment.focus({ preventScroll: true });
  comment.setSelectionRange(comment.value.length, comment.value.length);
  current = { element, close };
  return current;
}

function datesText(record) {
  const created = parseTime(record.created_at);
  const updated = parseTime(record.updated_at);
  let text = `Created ${formatFull(created) || record.created_at || ""}`;
  if (updated && formatFull(updated) !== formatFull(created)) text += `, edited ${formatFull(updated)}`;
  // The other person of a shared Project wrote it (§13).
  const by = typeof record.shared_author?.username === "string" ? record.shared_author.username.trim() : "";
  return by ? `By ${by} · ${text}` : text;
}

/** Under the passage, or over it when there is no room below; always on the screen. */
function place(element, at, fixed) {
  const rect = at || { left: 16, right: 16, top: 16, bottom: 16, width: 0, height: 0 };
  const margin = 8;
  const width = element.offsetWidth;
  const height = element.offsetHeight;
  const left = Math.max(margin, Math.min(window.innerWidth - width - margin, rect.left));
  let top = rect.bottom + margin;
  if (top + height > window.innerHeight - margin) top = rect.top - height - margin;
  top = Math.max(margin, Math.min(window.innerHeight - height - margin, top));
  element.style.left = `${left + (fixed ? 0 : window.scrollX)}px`;
  element.style.top = `${top + (fixed ? 0 : window.scrollY)}px`;
}

// ---------- a picture to upload: at most 2048 px, PNG for a screenshot or a drawing, JPEG for a photo ----------

async function decode(file) {
  if (typeof createImageBitmap === "function") {
    try { return await createImageBitmap(file, { imageOrientation: "from-image" }); } catch { /* below */ }
  }
  const url = URL.createObjectURL(file);
  try {
    const img = new Image();
    img.src = url;
    await img.decode();
    return img;
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function uploadPicture(file) {
  let image;
  try { image = await decode(file); } catch { throw new Error(`${file.name || "This file"} is not a picture Thoughts can read.`); }
  const width0 = image.width || image.naturalWidth;
  const height0 = image.height || image.naturalHeight;
  if (!width0 || !height0) throw new Error(`${file.name || "This file"} is not a picture Thoughts can read.`);
  const scale = Math.min(1, PICTURE_SIDE / Math.max(width0, height0));
  const width = Math.max(1, Math.round(width0 * scale));
  const height = Math.max(1, Math.round(height0 * scale));
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  canvas.getContext("2d").drawImage(image, 0, 0, width, height);
  image.close?.();
  const png = /^image\/(png|gif|bmp)$/.test(file.type);
  const type = png ? "image/png" : "image/jpeg";
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, type, png ? undefined : 0.88));
  if (!blob) throw new Error(`${file.name || "The picture"} could not be added.`);
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  const sha = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
  try {
    await request("/v1/objects", { method: "POST", body: blob, headers: { "Content-Type": type, "X-Content-SHA256": sha } });
  } catch (error) {
    throw new Error(`The picture could not be uploaded: ${error.message || error}`);
  }
  return { object_sha256: sha, media_type: type, width, height };
}


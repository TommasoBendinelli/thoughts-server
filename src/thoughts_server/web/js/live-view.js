// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// A live page shown through the Thoughts server (protocol/html-live-pages.md 6), with the feedback of
// §2.1: Like, Dislike and Comment… on a selection, as on a PDF, each with the feedback editor
// (feedback-editor.js), which also opens from the page's Feedback list.
//
// The server answers only for an address that is a live page of this Library (and of a host its operator
// allowed). The page runs sealed off: from the server's own address but in an opaque origin (the server's
// `Content-Security-Policy: sandbox`, never allow-same-origin), so it can read none of this app's storage. The one script the server adds to it reports the selection here by
// postMessage. It also reports scroll geometry and renders page pixels on request. Quotes and ink
// are never sent to that page (its own scripts would see them).

import { ApiError, capabilities, describeError, postJson } from "./api.js";
import { closeMenu, h, openDialog, openMenu, toast, uuid4 } from "./dom.js";
import { closeEditor, editorOpen, openFeedbackEditor } from "./feedback-editor.js";
import { deleteFeedback, originId, resolveFeedback, saveFeedback, setFeedbackDeleted } from "./feedback.js";
import { attachDrawing, showDrawing } from "./live-draw.js";
import { libraryData } from "./library-data.js";
import { pageTitle, projectFolders } from "./library-tree.js";

export const CAPABILITY = "live_page_views_v1";
const FEEDBACK_CAPABILITY = "document_feedback_html_attachment_v1";
const PENDING_KEY = "thoughts.web.live_page_open";
// The scroll position of the live page last shown in this browser tab, for a refresh: {address, x, y}.
const POSITION_KEY = "thoughts.web.live_page_position";
const VIEW_BASE = /^\/live\/[A-Za-z0-9_-]+\//;
const KIND_LABEL = { positive: "Liked", negative: "Disliked", question: "Question", other: "Comment" };

/** Whether this server shows live pages of this Library. */
export async function liveViewsAvailable() {
  return (await capabilities()).has(CAPABILITY);
}

// ---------- /app/?url=<address> ----------

/**
 * The address of an /app/?url=<address> (or /app/?<address>) link, kept for after the sign-in; the
 * link's query is taken off the address bar. A bare address's own #fragment arrives as location.hash.
 */
export function takeAddressFromLink() {
  const raw = location.search.replace(/^\?/, "");
  if (!raw) return;
  const params = new URLSearchParams(raw);
  let address = null;
  if (params.has("url")) address = params.get("url");
  else if (/^https?(:|%3A)/i.test(raw)) {
    try { address = decodeURIComponent(raw); } catch { address = raw; }
    if (location.hash && !location.hash.startsWith("#/")) address += location.hash;
  }
  if (!address) return;
  try { sessionStorage.setItem(PENDING_KEY, address); } catch { /* private mode: it opens now or never */ }
  pendingAddress = address;
  const route = location.hash.startsWith("#/") ? location.hash : "#/library";
  history.replaceState(null, "", location.pathname + route);
}

let pendingAddress = null;
let dismissView = null;

export function liveAddress(value) {
  try {
    const url = new URL(value);
    return (url.protocol === "http:" || url.protocol === "https:") && !url.username && !url.password ? url : null;
  } catch { return null; }
}

// Preserve the underlying tab and PDF parameters. Only the original page belongs in the
// fragment, never the temporary /live/ URL. Replacing it leaves the mounted tab untouched.
function liveRoute() {
  const [tab, search] = location.hash.split("?");
  return { tab: tab || "#/library", query: new URLSearchParams(search) };
}

function setLiveRoute(address, path) {
  const { tab, query } = liveRoute();
  if (address) query.set("live", address);
  else query.delete("live");
  if (path) query.set("livePath", path);
  else query.delete("livePath");
  history.replaceState(history.state, "", tab + (query.size ? "?" + query : ""));
}

// Navigation and sign-out dispose the frame without rewriting the destination.
export function unmountLiveView() {
  dismissView?.();
}

/** Restore a live view on refresh or open an incoming link once signed in. */
export async function openPendingAddress() {
  let incoming = pendingAddress;
  try { incoming = sessionStorage.getItem(PENDING_KEY) || incoming; sessionStorage.removeItem(PENDING_KEY); } catch { /* as above */ }
  pendingAddress = null;
  const { query } = liveRoute();
  const path = incoming ? null : query.get("livePath");
  const address = incoming || query.get("live");
  if (!address) return;
  if (!liveAddress(address)) {
    setLiveRoute(null);
    toast("Invalid live page address.", "error");
    return;
  }
  if (incoming) setLiveRoute(address);
  const route = location.hash;
  if (!libraryData.loaded) await libraryData.load().catch(() => {});
  const available = await liveViewsAvailable();
  if (location.hash !== route) return;
  if (!available) {
    setLiveRoute(null);
    offerTab(address, "This Thoughts server does not show live pages of your Library.");
    return;
  }
  const publication = libraryData.publications.get(query.get("file"));
  // A refresh (not a link) goes back to where the reader was on the page.
  await openLiveView(address, { typed: true, path, publication, resume: !incoming });
}

// ---------- opening a view ----------

function offerTab(address, reason) {
  openDialog((close) => h("div", { class: "dialog-body" },
    h("h2", { text: "Live page" }),
    h("p", { text: reason }),
    h("p", { class: "small muted ellipsis", text: address }),
    h("div", { class: "dialog-actions" },
      h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"),
      h("a", { class: "btn primary", href: address, target: "_blank", rel: "noopener noreferrer", on: { click: () => close(true) } },
        "Open in a new tab"))));
}

/**
 * Shows `address` through the server. Answers false when the server does not show it (views off, a host
 * it does not show), so the caller can open the address itself; true otherwise (shown, added, refused
 * with a message, or cancelled). `typed`: the user gave the address (an /app/?url= link): a refusal
 * offers a new tab here, and an address not in the Library is offered to be added.
 */
export async function openLiveView(address, { publication = null, path = null, typed = false, resume = false } = {}) {
  const route = location.hash;
  let answer;
  try {
    answer = await postJson("/v1/live-pages/view", path ? { url: address, path } : { url: address });
  } catch (error) {
    if (location.hash !== route) return true;
    if (typed) setLiveRoute(null);
    const code = error instanceof ApiError ? error.code : null;
    if (code === "not_a_live_page" && typed) return offerToAdd(address);
    if (code === "live_page_views_off" || code === "live_page_host_not_allowed") {
      if (typed) offerTab(address, describeError(error));
      return typed;
    }
    toast("The live page did not open: " + describeError(error), "error");
    return true;
  }
  if (location.hash === route) showView(address, answer, publication, resume);
  return true;
}

/** "Add it to your Library?": the address as a live page of a Project's folder, then shown. */
async function offerToAdd(address) {
  const projects = (libraryData.projects || [])
    .map((project) => ({ project, folders: [...projectFolders(project)] }))
    .filter((item) => item.folders.length)
    .sort((a, b) => String(a.project.name || "").localeCompare(String(b.project.name || "")));
  if (!projects.length) {
    offerTab(address, "This address is not a live page of your Library, and the Library has no Project to add it to.");
    return true;
  }
  let suggested = address;
  try { const url = new URL(address); suggested = url.host + (url.pathname !== "/" ? url.pathname : ""); } catch { /* as typed */ }
  const choice = await openDialog((close) => {
    const select = h("select", { class: "input" }, ...projects.map((item, index) =>
      h("option", { value: String(index) }, item.project.name || item.folders[0])));
    const title = h("input", { class: "input", type: "text", maxlength: 200, value: suggested, autofocus: true });
    const form = h("form", { class: "dialog-body" },
      h("h2", { text: "Add to your Library?" }),
      h("p", { text: "Thoughts shows only the live pages of your Library. Add this address as a live page:" }),
      h("p", { class: "small muted ellipsis", text: address }),
      h("label", { class: "small" }, "Project", select),
      h("label", { class: "small" }, "Title", title),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"),
        h("button", { class: "btn primary", type: "submit" }, "Add and open")));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const item = projects[Number(select.value)];
      close({ folder: item.folders[0], title: title.value.trim() });
    });
    return form;
  });
  if (!choice) return true;
  try {
    await postJson("/v1/live-pages", { folder: choice.folder, url: address, title: choice.title || suggested });
  } catch (error) {
    toast("The page was not added: " + describeError(error), "error");
    return true;
  }
  libraryData.load().catch(() => {});
  toast("Added to your Library");
  return openLiveView(address, { typed: true });
}

// ---------- the view ----------

/** The PDF a record of this page names: one of its folder that links the page, else the folder's first. */
function pdfOf(page, publication) {
  if (publication?.document_id && publication.project === page.folder) return publication;
  const own = [...libraryData.publications.values()].filter((pub) => pub.project === page.folder && pub.document_id && pub.sha256)
    .sort((a, b) => String(a.filename).localeCompare(String(b.filename)));
  return own.find((pub) => (pub.source_resources || []).some((item) => item?.path === page.path)) || own[0] || null;
}

function pageFeedback(path) {
  if (!path) return [];
  return libraryData.feedback.filter((record) => !record.deleted && record.view === "html_attachment"
    && record.anchor?.html_attachment?.path === path);
}

/** Where a view opens, inside this server: "/live/<view>/". */
function viewBaseOf(open) {
  try { return VIEW_BASE.exec(new URL(open, location.href).pathname)?.[0] || ""; } catch { return ""; }
}

function savedPosition(address) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(POSITION_KEY) || "null");
    return saved && saved.address === address && Number.isFinite(saved.x) && Number.isFinite(saved.y) ? saved : null;
  } catch { return null; }
}

function showView(address, answer, publication, resume = false) {
  unmountLiveView();
  const page = answer.page || {};
  const title = page.title || pageTitle(page) || address;
  const pdf = pdfOf(page, publication);
  let feedbackOn = false;
  let kinds = false;
  let drawings = false;
  let pictures = false;
  capabilities().then((caps) => {
    feedbackOn = caps.has(FEEDBACK_CAPABILITY) && caps.has("document_feedback_v1");
    drawings = feedbackOn && caps.has("document_feedback_html_drawing_v1");
    kinds = feedbackOn && caps.has("document_feedback_kinds_v1");
    pictures = feedbackOn && caps.has("document_feedback_pictures_v1");
  });

  // No sandbox attribute: the server's answer carries `Content-Security-Policy: sandbox` without
  // allow-same-origin (html-live-pages.md 6.2), which seals the page off in every browser, opened here or on
  // its own; some embedded browsers refuse to load a frame that the attribute sandboxes.
  const frame = h("iframe", { class: "html-page-frame", title, referrerpolicy: "no-referrer" });
  frame.src = answer.open;
  const sourceUrl = new URL(address);
  let hash = sourceUrl.hash;
  setLiveRoute(sourceUrl.href, page.path);
  // Where the page is (the bridge's `place` messages): its address in `sourceUrl` and the app's route, and
  // `here`, the same place in this view, which Reload opens. The page's query and #fragment hold its view
  // (a chosen tab, filter or dataset) on many pages, so both come back after a Reload or a refresh.
  let viewBase = viewBaseOf(answer.open);
  let here = answer.open;
  let position = null;
  let resumeAt = resume ? savedPosition(sourceUrl.href) : null;
  let saveTimer = 0;
  const savePosition = () => {
    saveTimer = 0;
    if (!position) return;
    try { sessionStorage.setItem(POSITION_KEY, JSON.stringify({ address: sourceUrl.href, x: position.x, y: position.y })); } catch { /* private mode */ }
  };
  const movedTo = (place) => {
    if (!viewBase || typeof place !== "string" || place.length > 4096) return;
    let next;
    try { next = new URL(place, sourceUrl.origin + "/"); } catch { return; }
    if (next.origin !== sourceUrl.origin || next.username || next.password) return;
    here = viewBase + place;
    if (next.href === sourceUrl.href) return;
    sourceUrl.href = next.href;
    hash = sourceUrl.hash;
    direct.href = sourceUrl.href;
    setLiveRoute(sourceUrl.href, page.path);
  };
  const count = h("span", { class: "count", hidden: true });
  const listButton = h("button", { class: "btn small ghost", type: "button", title: "Feedback on this page" }, "Feedback", count);
  const draw = h("button", { class: "btn small ghost", type: "button", title: "Draw on this page" }, "Draw");
  const reload = h("button", { class: "btn small ghost", type: "button" }, "Reload");
  const direct = h("a", { class: "btn small ghost", href: address, target: "_blank", rel: "noopener noreferrer",
    title: "Open the address itself in a new tab (on a device of its network)" }, "Open directly");
  const closeButton = h("button", { class: "btn small", type: "button", "aria-label": "Close the page" }, "Close");
  const shell = h("div", { class: "html-page live-page", role: "dialog", "aria-modal": "true", "aria-label": title },
    h("div", { class: "html-page-bar" },
      h("div", { class: "grow ellipsis" }, h("strong", { text: title }),
        h("span", { class: "small muted", text: ` · Live · ${page.live_url || address}` })),
      draw, listButton, reload, direct, closeButton),
    frame);

  let bar = null;
  const hideBar = () => { bar?.remove(); bar = null; };
  const clearSelection = () => { try { frame.contentWindow?.postMessage({ thoughtsLivePage: 1, type: "clear" }, "*"); } catch { /* gone */ } };

  let loadedAt = new Date().toISOString();
  frame.addEventListener("load", () => { loadedAt = new Date().toISOString(); });
  let drawingAnchor;
  const ink = attachDrawing({
    frame, header: shell.firstElementChild, start: draw,
    canSave: () => !!pdf && drawings,
    onStart() {
      hideBar();
      clearSelection();
      drawingAnchor = { text: "Drawing", hash, loadedAt };
    },
    onSave(drawing, comment) {
      saveFeedback(newRecord(drawingAnchor, "neutral", "drawing", comment, drawing), null);
      toast("Drawing saved. Open it in Feedback.");
    },
  });

  const showCount = () => {
    const n = pageFeedback(page.path).length;
    count.hidden = !n;
    count.textContent = String(n);
  };
  showCount();
  const unsubscribe = libraryData.subscribe(showCount);

  /** A record of the page (§8), not saved yet. */
  function newRecord(selection, polarity, kind = null, comment = "", drawing = null) {
    const now = new Date().toISOString();
    const origin = originId();
    const record = {
      schema_version: 1,
      feedback_id: uuid4(),
      polarity,
      comment: comment.trim(),
      view: "html_attachment",
      anchor: {
        version: 1,
        quote: { exact: selection.text.slice(0, 4000), prefix: selection.prefix || "", suffix: selection.suffix || "" },
        pdf: { document_id: pdf.document_id, pdf_sha256: pdf.sha256.toLowerCase(), regions: [] },
        html_attachment: { path: page.path, sha256: page.sha256 },
        page_state: { hash: selection.hash || "" },
      },
      revision: 1,
      created_at: now,
      updated_at: now,
      created_origin_id: origin,
      origin_id: origin,
      deleted: false,
      review_version: { pdf_sha256: pdf.sha256.toLowerCase(), source_built: !!libraryData.sourceBuilt(pdf.filename) },
    };
    if (drawing) {
      record.drawing = drawing;
      record.anchor.live = { address, loaded_at: selection.loadedAt };
    }
    if (kind) record.kind = kind;
    return record;
  }

  /** The feedback editor of `record` (feedback-editor.js), on the screen at `at`. */
  function edit(record, { isNew = false, at = null } = {}) {
    hideBar();
    closeMenu();
    openFeedbackEditor({
      record, isNew, at: at || listButton.getBoundingClientRect(), fixed: true, pictures, origin: originId, intoFrame: frame,
      write: (next, base) => saveFeedback(next, base),
      remove: (current) => deleteFeedback(current),
      resolve: (current, resolve) => resolveFeedback(current, resolve),
      // The passage of a page is its quote and page state: changing it is left to the apps.
      changePassage: null,
    });
  }

  /** Where the selection is on the screen (it reports its rect in the frame). */
  function selectionRect(selection) {
    const box = frame.getBoundingClientRect();
    const rect = selection.rect || { left: 0, top: 0, width: 0, height: 0 };
    return { left: box.left + rect.left, top: box.top + rect.top, right: box.left + rect.left + rect.width, bottom: box.top + rect.top + rect.height };
  }

  // Like and Dislike: saved at once, then the editor; Comment…: the editor, saved once it says something.
  function quick(selection, polarity) {
    const record = saveFeedback(newRecord(selection, polarity), null);
    clearSelection();
    edit(record, { at: selectionRect(selection) });
  }

  function comment(selection) {
    const record = newRecord(selection, "neutral", "other");
    clearSelection();
    edit(record, { isNew: true, at: selectionRect(selection) });
  }

  function showBar(selection) {
    hideBar();
    if (!feedbackOn) return;
    const action = (label, fn) => h("button", { class: "btn small", type: "button", on: { click: fn } }, label);
    bar = pdf
      ? h("div", { class: "selection-bar live-selection-bar", role: "toolbar", "aria-label": "Feedback on the selection" },
        action("Like", () => quick(selection, "positive")),
        action("Dislike", () => quick(selection, "negative")),
        kinds ? action("Comment…", () => comment(selection)) : null)
      : h("div", { class: "selection-bar live-selection-bar small muted", style: "padding:6px 12px", role: "status",
        text: "Feedback needs a PDF in this page's Project." });
    document.body.append(bar);
    const box = frame.getBoundingClientRect();
    const rect = selection.rect || { left: 0, top: 0, width: 0, height: 0 };
    const above = box.top + rect.top - bar.offsetHeight - 8;
    const below = box.top + rect.top + rect.height + 8;
    const left = box.left + rect.left + rect.width / 2 - bar.offsetWidth / 2;
    bar.style.left = `${Math.max(8, Math.min(window.innerWidth - bar.offsetWidth - 8, left))}px`;
    bar.style.top = `${above >= box.top ? above : Math.min(below, window.innerHeight - bar.offsetHeight - 8)}px`;
  }

  // Only the frame's own messages, and only these shapes: the page may send anything.
  const onMessage = (event) => {
    if (event.source !== frame.contentWindow) return;
    const data = event.data;
    if (!data || data.thoughtsLivePage !== 1 || typeof data.type !== "string") return;
    if (typeof data.place === "string") movedTo(data.place);
    else if (typeof data.hash === "string" && data.hash.length <= 2048 && data.hash !== hash
        && (!data.hash || data.hash.startsWith("#"))) {
      sourceUrl.hash = data.hash;
      hash = sourceUrl.hash;
      here = here.split("#")[0] + hash;
      direct.href = sourceUrl.href;
      setLiveRoute(sourceUrl.href, page.path);
    }
    if (data.type === "ready" && resumeAt) {
      const { x, y } = resumeAt;
      resumeAt = null;
      try { frame.contentWindow?.postMessage({ thoughtsLivePage: 1, type: "restore", x, y }, "*"); } catch { /* gone */ }
    }
    if (data.type === "position" && Number.isFinite(data.x) && Number.isFinite(data.y)) {
      position = { x: data.x, y: data.y };
      if (!saveTimer) saveTimer = setTimeout(savePosition, 300);
    }
    ink.message(data);
    if (ink.active || data.type !== "selection") return;
    const text = typeof data.text === "string" ? data.text.slice(0, 4000) : "";
    if (!text.trim()) { hideBar(); return; }
    const number = (value) => (Number.isFinite(value) ? value : 0);
    const rect = data.rect && typeof data.rect === "object" ? data.rect : {};
    showBar({
      text,
      prefix: typeof data.prefix === "string" ? data.prefix.slice(-32) : "",
      suffix: typeof data.suffix === "string" ? data.suffix.slice(0, 32) : "",
      hash,
      rect: { left: number(rect.left), top: number(rect.top), width: number(rect.width), height: number(rect.height) },
    });
  };
  window.addEventListener("message", onMessage);

  let clearNotice;
  async function clearFeedback(records) {
    closeMenu();
    listButton.focus();
    const total = records.length === 1 ? "1 feedback item" : `${records.length} feedback items`;
    const confirmed = await openDialog((close) => h("div", { class: "dialog-body" },
      h("h2", { text: "Clear all feedback on this page?" }),
      h("p", { text: `This removes ${total} from “${title}” across your devices, including any saved drawings.` }),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn", type: "button", autofocus: true, on: { click: () => close(false) } }, "Cancel"),
        h("button", { class: "btn danger", type: "button", on: { click: () => close(true) } }, "Clear all"))));
    if (!confirmed || !shell.isConnected) return;
    // A background sync may have changed the list while the menu or confirmation was open.
    const current = pageFeedback(page.path);
    const revisions = new Map(records.map((r) => [r.feedback_id, r.revision]));
    if (current.length !== records.length || current.some((r) => !revisions.has(r.feedback_id) || revisions.get(r.feedback_id) !== r.revision)) {
      toast("Feedback changed. Open Feedback to review it and try again.", "error");
      return;
    }
    const removed = setFeedbackDeleted(current, true);
    clearNotice?.remove();
    clearNotice = toast(["Feedback cleared. ", h("button", { type: "button", class: "feedback-undo", on: { click: () => {
      clearNotice.remove();
      if (shell.isConnected) setFeedbackDeleted(removed, false);
    } } }, "Undo")], "", 5000);
  }

  listButton.addEventListener("click", () => {
    const records = pageFeedback(page.path).sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    const items = records.length
      ? records.map((record) => record.kind === "drawing" && record.drawing
        ? h("button", { type: "button", class: "drawing-entry", on: { click: () => showDrawing(record) } },
          "Drawing · " + new Date(record.created_at).toLocaleString(),
          record.comment ? h("span", { class: "small muted ellipsis", text: record.comment }) : null)
        : h("button", { type: "button", class: "feedback-entry", title: "Open this feedback",
          on: { click: () => edit(record, { at: listButton.getBoundingClientRect() }) } },
        h("span", { class: "entry-head" },
          h("span", { class: `chip ${record.polarity === "positive" ? "ok" : record.polarity === "negative" ? "danger" : "warn"}`,
            text: KIND_LABEL[record.polarity === "neutral" ? record.kind : record.polarity] || "Feedback" }),
          record.starred && record.kind !== "other" ? h("span", { class: "entry-star", title: "Starred for the Mental Model", text: "★" }) : null),
        h("span", { class: "small", text: `“${record.anchor?.quote?.exact || ""}”` }),
        record.comment ? h("span", { class: "pre small muted", text: record.comment }) : null))
      : [h("div", { class: "menu-head small muted", text: "No feedback on this page yet. Select text on the page to add some." })];
    if (records.length) {
      items.push(h("button", { class: "clear-page-feedback", type: "button",
        on: { click: () => clearFeedback(records) } }, "Clear all feedback…"));
    }
    const menu = openMenu(listButton, items);
    menu.classList.add("live-feedback-menu");
  });
  // Reload opens the page where it is, in a fresh view (an old one ends after 12 hours or when the server
  // restarts), and scrolls back to where the reader was.
  reload.addEventListener("click", async () => {
    hideBar();
    resumeAt = position;
    let target = here;
    try {
      const fresh = await postJson("/v1/live-pages/view", { url: sourceUrl.href, path: page.path });
      const base = viewBaseOf(fresh.open);
      if (base) { viewBase = base; target = fresh.open; }
    } catch { /* the current view, while it lasts */ }
    if (!shell.isConnected) return;
    frame.src = "about:blank";
    requestAnimationFrame(() => { frame.src = target; });
  });

  const opener = document.activeElement;
  dismissView = () => {
    dismissView = null;
    closeEditor();
    hideBar();
    clearNotice?.remove();
    ink.dispose();
    closeMenu();
    unsubscribe?.();
    window.removeEventListener("message", onMessage);
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", hideBar);
    clearTimeout(saveTimer);
    savePosition();
    shell.remove();
    if (opener?.isConnected) opener.focus({ preventScroll: true });
  };
  const done = () => {
    setLiveRoute(null);
    unmountLiveView();
  };
  const onKey = (event) => {
    // Esc closes the feedback editor first, not the page.
    if (document.querySelector("dialog[open]") || editorOpen()) return;
    if (ink.active) { ink.key(event); return; }
    if (event.key === "Escape") { event.preventDefault(); done(); }
  };
  closeButton.addEventListener("click", done);
  document.addEventListener("keydown", onKey, true);
  window.addEventListener("resize", hideBar);
  document.body.append(shell);
  closeButton.focus();
}

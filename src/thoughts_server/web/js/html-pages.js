// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// A source folder's HTML pages, opened from a PDF's thoughts-html: links (protocol/html-pages.md).
// The folder is a docs-* folder or a Project's default folder (.thoughts/projects/<id>/default).
//
// A live page (protocol/html-live-pages.md) is a stub naming an address. Where the server shows live
// pages of this Library (live_page_views_v1, html-live-pages.md 6) it opens there, sealed off, with
// feedback on selections (live-view.js); otherwise, since this app's policy forbids framing another
// origin, the address opens in a new browser tab. Either way after asking once per origin in this
// browser ("This page loads <origin> from the network. Open it?"). An embedded page, a snapshot of a
// live page too, is shown sealed off: in a sandboxed frame without its scripts.

import { describeError, getBytes, getJson } from "./api.js";
import { formatBytes, h, openDialog, store, toast } from "./dom.js";
import { liveAddress, liveViewsAvailable, openLiveView } from "./live-view.js";

const ORIGINS_KEY = "thoughts.web.live_page_origins";
const LISTING_FRESH_MS = 60000;
// A page this large is not put into a frame here; the apps open it.
const MAX_SHOWN_BYTES = 25 * 1024 * 1024;
const listings = new Map(); // folder -> {at, promise, pages: Map<path, page> | null}
const CONNECTED_FOLDER = /^docs-[A-Za-z0-9_.-]+$/;
const DEFAULT_FOLDER = /^\.thoughts\/projects\/[0-9a-f]{64}\/(?:default|documents)$/;

/** The source folder a docs-root path belongs to: its docs-* folder or its Project's default folder. */
export function pageFolder(path) {
  const parts = String(path || "").split("/");
  if (CONNECTED_FOLDER.test(parts[0])) return parts[0];
  const head = parts.slice(0, 4).join("/");
  return parts.length >= 4 && DEFAULT_FOLDER.test(head) ? head : null;
}

function isFolder(value) {
  return CONNECTED_FOLDER.test(value || "") || DEFAULT_FOLDER.test(value || "");
}

/** The page path a thoughts-html: link names; a path without its folder is in `folder`. */
export function pagePath(href, folder) {
  let path = String(href).replace(/^thoughts-html:/i, "").split("#")[0].split("?")[0];
  try { path = decodeURIComponent(path); } catch { /* keep it as written */ }
  path = path.replace(/^\/+/, "");
  if (!pageFolder(path) && folder) path = `${folder}/${path}`;
  return path;
}

/** The folder's pages by path (listed and unlisted), read from the server at most once a minute. */
function folderPages(folder, { force = false } = {}) {
  const known = listings.get(folder);
  if (!force && known && Date.now() - known.at < LISTING_FRESH_MS) return known.promise;
  const entry = { at: Date.now(), pages: null, promise: null };
  entry.promise = getJson(`/v1/html-pages?folder=${encodeURIComponent(folder)}`).then((listing) => {
    const pages = new Map();
    for (const page of listing.pages || []) pages.set(page.path, page);
    for (const page of listing.unlisted_pages || []) if (!pages.has(page.path)) pages.set(page.path, page);
    entry.pages = pages;
    return pages;
  });
  entry.promise.catch(() => { if (listings.get(folder) === entry) listings.delete(folder); });
  listings.set(folder, entry);
  return entry.promise;
}

/** Reads the folder's pages ahead of a click, so a live page can open at once. */
export function prefetchPages(folder) {
  if (isFolder(folder)) folderPages(folder).catch(() => {});
}

function allowedOrigins() {
  const value = store.getJson(ORIGINS_KEY, []);
  return new Set(Array.isArray(value) ? value : []);
}

function allowOrigin(origin) {
  const origins = allowedOrigins();
  origins.add(origin);
  store.setJson(ORIGINS_KEY, [...origins].slice(-200));
}

/** Opens the address in a new tab, the way a link with target=_blank does. */
function openTab(address) {
  const link = h("a", { href: address, target: "_blank", rel: "noopener noreferrer", hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
  toast("Opened in a new tab");
}

/**
 * A live page: through the server where it shows this Library's live pages, else its address in a new
 * tab. The first time for an origin, ask; for a tab the Open button is itself a link to the address,
 * so the browser opens the tab from the click.
 */
async function openLive(address, { title = "", immediate = false, page = null, publication = null } = {}) {
  const url = liveAddress(address);
  if (!url) {
    toast("This live page's address cannot be opened: " + address, "error");
    return;
  }
  if (await liveViewsAvailable()) {
    if (!allowedOrigins().has(url.origin)) {
      const open = await openDialog((close) => h("div", { class: "dialog-body" },
        h("h2", { text: title || "Live page" }),
        h("p", { text: `This page loads ${url.origin} from the network. Open it?` }),
        h("p", { class: "small muted", text: "The Thoughts server fetches it for you and shows it sealed off from Thoughts." }),
        h("div", { class: "dialog-actions" },
          h("button", { class: "btn ghost", type: "button", on: { click: () => close(false) } }, "Cancel"),
          h("button", { class: "btn primary", type: "button", on: { click: () => close(true) } }, "Open"))));
      if (!open) return;
      allowOrigin(url.origin);
    }
    if (await openLiveView(url.href, { publication, path: page?.path || null })) return;
    immediate = false; // the click is spent: the dialog's link opens the tab
  }
  const known = allowedOrigins().has(url.origin);
  // A tab may open without a further click only while the browser still counts the user's click.
  if (known && immediate && navigator.userActivation?.isActive !== false) {
    openTab(url.href);
    return;
  }
  openDialog((close) => {
    const open = h("a", {
      class: "btn primary", href: url.href, target: "_blank", rel: "noopener noreferrer",
      on: { click: () => { allowOrigin(url.origin); close(true); toast("Opened in a new tab"); } },
    }, known ? "Open in a new tab" : "Open");
    return h("div", { class: "dialog-body" },
      h("h2", { text: title || "Live page" }),
      known
        ? h("p", { text: `Live · ${url.href}` })
        : h("p", { text: `This page loads ${url.origin} from the network. Open it?` }),
      h("p", { class: "small muted", text: "It opens in a new tab of this browser, so an address at localhost is this computer." }),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"), open));
  });
}

/** An embedded page (a snapshot too), shown sealed off: no scripts, no network, its own origin. */
function showEmbedded(page, html, document_) {
  const title = (document_?.title || "").trim() || page.path.split("/").pop();
  const frame = h("iframe", { class: "html-page-frame", sandbox: "", title, referrerpolicy: "no-referrer" });
  frame.srcdoc = html;
  const close = h("button", { class: "btn small", type: "button", "aria-label": "Close the page" }, "Close");
  const taken = page.snapshot_at ? new Date(page.snapshot_at) : null;
  const when = taken && !Number.isNaN(taken.getTime()) ? `, ${taken.toLocaleString()}` : "";
  const note = page.snapshot_of
    ? `Snapshot of ${page.snapshot_of}${when}`
    : "Shown without its scripts: Thoughts on the Mac or phone runs it.";
  const shell = h("div", { class: "html-page", role: "dialog", "aria-modal": "true", "aria-label": title },
    h("div", { class: "html-page-bar" },
      h("div", { class: "grow ellipsis" }, h("strong", { text: title }), h("span", { class: "small muted", text: " · " + note })),
      close),
    frame);
  // Closed, the page gives the focus back to what opened it (a Library row, a link of the PDF).
  const opener = document.activeElement;
  const done = () => {
    shell.remove();
    document.removeEventListener("keydown", onKey, true);
    if (opener?.isConnected) opener.focus({ preventScroll: true });
  };
  const onKey = (event) => { if (event.key === "Escape") { event.preventDefault(); done(); } };
  close.addEventListener("click", done);
  document.addEventListener("keydown", onKey, true);
  document.body.append(shell);
  close.focus();
}

function stubAddress(document_) {
  const meta = document_?.querySelector('meta[name="thoughts-live-page" i]');
  return meta ? meta.getAttribute("content") || "" : null;
}

/**
 * Opens a thoughts-html: link of the PDF `publication` (its folder resolves a path without one):
 * a live page in a new tab, an embedded page in a sealed-off frame.
 */
export async function openPageLink(href, { publication = null } = {}) {
  const path = pagePath(href, publication?.project);
  const folder = pageFolder(path);
  // While the folder's list is at hand, a live page opens within the click.
  const known = listings.get(folder);
  const ready = known && known.pages && Date.now() - known.at < LISTING_FRESH_MS ? known.pages.get(path) : null;
  if (ready?.live_url) {
    openLive(ready.live_url, { immediate: true, page: ready, publication });
    return;
  }
  let page = ready;
  try {
    if (!page && folder) page = (await folderPages(folder)).get(path) || null;
  } catch (error) {
    if (error?.status !== 404) toast("The page list did not load: " + describeError(error), "error");
  }
  if (!page) {
    // The version the PDF carries, when the folder's list does not have it.
    const resource = (publication?.source_resources || []).find((item) => item?.kind === "html_attachment" && item.path === path);
    if (resource) page = { path, sha256: resource.object_sha256 || resource.sha256, size_bytes: resource.size_bytes };
  }
  if (!page?.sha256) {
    toast(`This HTML page is not on the server: ${path}. Sync the Mac and try again.`, "error");
    return;
  }
  if (page.live_url) {
    openLive(page.live_url, { page, publication });
    return;
  }
  if (page.size_bytes > MAX_SHOWN_BYTES) {
    toast(`This page has ${formatBytes(page.size_bytes)}: open it in Thoughts on the Mac or phone.`, "error");
    return;
  }
  let html;
  try {
    html = new TextDecoder("utf-8").decode(await getBytes(`/v1/objects/${page.sha256}`));
  } catch (error) {
    toast("The page did not load: " + describeError(error), "error");
    return;
  }
  const parsed = new DOMParser().parseFromString(html, "text/html");
  const address = stubAddress(parsed);
  if (address !== null) {
    openLive(address, { title: parsed.title, page, publication });
    return;
  }
  showEmbedded(page, html, parsed);
}

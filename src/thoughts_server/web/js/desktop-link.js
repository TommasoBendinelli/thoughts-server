// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// "Open in Thoughts Desktop" on the PDF viewer bar (protocol/web-app.md, Open in Thoughts Desktop):
// a link to the document at the page on screen in the Mac or Windows app. The link is the page
// link the apps open (Shell::openPageLink) and the server's /open/document page offers.

import { h, toast } from "./dom.js";

// As the apps read a page link: a lowercase UUID and a PDF's SHA-256.
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const MAX_PAGE = 2147483647;
// How long the page waits after a click before it says the app may be missing.
export const HINT_DELAY_MS = 1500;

/**
 * thoughts://open/document/<document_id>?page=N&first=1&version=<pdf sha256>, or null when the id or
 * the hash cannot make one. The apps want all three parameters: page N of the PDF on screen (first=1:
 * the link counts from the PDF's first page), and that PDF's hash, so an app whose copy is another
 * version opens the page with a note that the pagination may have changed. A page that is not a
 * whole number of at least 1 is 1.
 */
export function desktopDocumentLink({ documentId, pdfSha256, page }) {
  const id = String(documentId || "").trim().toLowerCase();
  const version = String(pdfSha256 || "").trim().toLowerCase();
  if (!UUID.test(id) || !SHA256.test(version)) return null;
  return `thoughts://open/document/${id}?page=${linkPage(page)}&first=1&version=${version}`;
}

function linkPage(page) {
  const number = Math.floor(Number(page));
  return Number.isFinite(number) && number >= 1 ? Math.min(number, MAX_PAGE) : 1;
}

/**
 * The bar's link: `state()` gives {documentId, pdfSha256, page} as they are now. Call update() when
 * they change; it is hidden while they make no link. A click lets the browser give the link to the
 * app. A browser that knows no app for it does nothing, so when this page still has the focus a
 * moment later a note says Thoughts Desktop is needed.
 */
export function desktopLinkButton({ state }) {
  const link = h("a", { class: "btn small desktop-open", hidden: true, "aria-label": "Open in Thoughts Desktop" },
    // One inline label: the button lays its children out as flex items, which drop their spaces.
    h("span", {}, "Open in ", h("span", { class: "wide-only" }, "Thoughts "), "Desktop"));
  const update = () => {
    const current = state();
    const url = desktopDocumentLink(current);
    link.hidden = !url;
    if (!url) { link.removeAttribute("href"); return null; }
    link.href = url;
    link.title = `Open page ${linkPage(current.page)} of this document in Thoughts Desktop, ` +
      "the Mac and Windows app (it must be installed on this computer)";
    return url;
  };
  let watching = null;
  const stopWatching = () => { watching?.(); watching = null; };
  link.addEventListener("click", (event) => {
    // The page now on screen, even if the bar was not told yet.
    if (!update()) { event.preventDefault(); return; }
    stopWatching();
    let away = false;
    const left = () => { away = true; };
    const hidden = () => { if (document.visibilityState === "hidden") away = true; };
    window.addEventListener("blur", left);
    window.addEventListener("pagehide", left);
    document.addEventListener("visibilitychange", hidden);
    const timer = setTimeout(() => {
      const stayed = !away && document.hasFocus();
      stopWatching();
      if (stayed) {
        toast("Nothing opened? This needs Thoughts Desktop (Mac or Windows) on this computer, " +
          "signed in to this Library.", "", 8000);
      }
    }, HINT_DELAY_MS);
    watching = () => {
      clearTimeout(timer);
      window.removeEventListener("blur", left);
      window.removeEventListener("pagehide", left);
      document.removeEventListener("visibilitychange", hidden);
    };
  });
  return { element: link, update, dispose: stopWatching };
}

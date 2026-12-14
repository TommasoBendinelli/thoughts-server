// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Open in Thoughts Desktop on the PDF viewer bar of Thoughts Web (web/js/desktop-link.js): its link, label,
// tooltip and the note when no app opened the link, on a stand-in bar in a local browser; nothing leaves it.
// Run with playwright-core: NODE_PATH=<its node_modules> CHROMIUM=<chromium> node tests/desktop_link_browser.cjs
const {chromium} = require("playwright-core");
const assert = require("node:assert/strict");
const web = "src/thoughts_server/web";
const DOCUMENT_ID = "0190a000-0000-4000-8000-00000000000d";
const SHA = "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4";
const link = page => `thoughts://open/document/${DOCUMENT_ID}?page=${page}&first=1&version=${SHA}`;
const html = `<!doctype html><link rel="stylesheet" href="/app/app.css"><div id="toasts" class="toasts"></div>
  <div class="viewer-shell"><div class="viewer-bar" id="bar"><div class="doc-title ellipsis">Example paper</div>
    <button class="btn small icon zoom" type="button">−</button><button class="btn small icon zoom" type="button">+</button></div></div>
  <script type="module">
    import { desktopLinkButton, HINT_DELAY_MS } from "/app/js/desktop-link.js";
    window.state = { documentId: null, pdfSha256: null, page: 1 };
    window.desktop = desktopLinkButton({ state: () => window.state });
    document.getElementById("bar").append(window.desktop.element);
    window.desktop.update();
    window.hintDelay = HINT_DELAY_MS;
    window.ready = true;
  </script>`;

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM});
  try {
    const context = await browser.newContext({viewport: {width: 1200, height: 700}});
    const p = await context.newPage();
    p.setDefaultTimeout(5000);
    const errors = [];
    p.on("pageerror", e => { errors.push(e.message); console.error(e.message); });
    const serve = async target => target.route("**/*", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/") return route.fulfill({contentType: "text/html", body: html});
      if (path.startsWith("/app/")) return route.fulfill({path: web + path.slice(4)});
      return route.abort();
    });
    await serve(p);
    await p.goto("http://localhost/");
    await p.waitForFunction(() => window.ready);
    const button = p.locator("a.desktop-open");
    const set = async state => p.evaluate(s => { Object.assign(window.state, s); window.desktop.update(); }, state);

    // No document id or PDF yet: no link.
    assert.equal(await button.isHidden(), true);
    assert.equal(await button.getAttribute("href"), null);
    await set({documentId: DOCUMENT_ID});
    assert.equal(await button.isHidden(), true);
    console.log("Without the document's id and PDF there is no link.");

    // The document, its PDF and the page on screen; the bar follows the page.
    await set({pdfSha256: SHA, page: 2});
    assert.equal(await button.isVisible(), true);
    assert.equal(await button.getAttribute("href"), link(2));
    assert.equal(await button.innerText(), "Open in Thoughts Desktop");
    assert.match(await button.getAttribute("title"), /^Open page 2 of this document in Thoughts Desktop, the Mac and Windows app/);
    assert.equal(await p.getByRole("link", {name: "Open in Thoughts Desktop"}).count(), 1);
    await set({page: 4});
    assert.equal(await button.getAttribute("href"), link(4));
    assert.match(await button.getAttribute("title"), /^Open page 4 /);
    console.log("The link names the document, its PDF and the page on screen.");

    // A click reads the page now on screen, even if the bar was not told.
    await p.evaluate(() => { window.state.page = 7; });
    await button.click();
    assert.equal(await button.getAttribute("href"), link(7));
    // No app took the link (this browser has none) and the page kept the focus: the note.
    const note = p.locator(".toast").filter({hasText: "needs Thoughts Desktop"});
    await note.waitFor({timeout: 4000});
    assert.match(await note.innerText(), /^Nothing opened\? This needs Thoughts Desktop \(Mac or Windows\) on this computer, signed in to this Library\.$/);
    assert.equal(new URL(p.url()).protocol, "http:");
    console.log("With no app for the link, the page stays and a note says Thoughts Desktop is needed.");

    // An app took it (the window lost the focus): no note.
    await p.evaluate(() => document.querySelectorAll(".toast").forEach(t => t.remove()));
    await button.click();
    await p.evaluate(() => window.dispatchEvent(new Event("blur")));
    await p.waitForTimeout(await p.evaluate(() => window.hintDelay) + 500);
    assert.equal(await p.locator(".toast").count(), 0);
    console.log("When the app takes the focus, no note.");

    // A medium window: shorter; a phone's width: none.
    await p.setViewportSize({width: 800, height: 700});
    assert.equal(await button.innerText(), "Open in Desktop");
    assert.equal(await p.getByRole("link", {name: "Open in Thoughts Desktop"}).count(), 1);
    await p.setViewportSize({width: 500, height: 700});
    assert.equal(await button.isHidden(), true);
    console.log("Shorter on a medium window, none on a phone's width.");

    // A touch-only device: none, whatever its width.
    const touch = await browser.newContext({viewport: {width: 1024, height: 768}, hasTouch: true, isMobile: true});
    const t = await touch.newPage();
    await serve(t);
    await t.goto("http://localhost/");
    await t.waitForFunction(() => window.ready);
    await t.evaluate(s => { Object.assign(window.state, s); window.desktop.update(); }, {documentId: DOCUMENT_ID, pdfSha256: SHA, page: 1});
    assert.equal(await t.evaluate(() => matchMedia("(hover: none) and (pointer: coarse)").matches), true);
    assert.equal(await t.locator("a.desktop-open").isHidden(), true);
    await touch.close();
    console.log("None on a touch-only tablet.");
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });

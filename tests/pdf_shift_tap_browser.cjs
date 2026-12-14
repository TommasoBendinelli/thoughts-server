// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// A Shift tap on a Library PDF in Thoughts Web (web/js/pdf-draw.js, shift-tap.js) is Draw, and the next one
// Save. pdf-draw.js runs on stand-in pages (no PDF needed) in a local Chromium; nothing leaves the browser.
// Run with playwright-core: NODE_PATH=<its node_modules> CHROMIUM=<chromium> node tests/pdf_shift_tap_browser.cjs
const {chromium} = require("playwright-core");
const assert = require("node:assert/strict");
const web = "src/thoughts_server/web";
const page = n => `<div class="pdf-page" data-page="${n}" style="position:relative;width:600px;height:300px;background:#f4f4f4">
  <div class="textLayer" style="position:absolute;inset:0"><span style="position:absolute;left:20px;top:20px;font:16px sans-serif;color:#000">Words on page ${n} that a click with Shift selects up to where it was.</span></div></div>`;
const html = `<!doctype html><link rel="stylesheet" href="/app/app.css"><div id="toasts" class="toasts"></div>
  <div class="viewer-bar" id="bar"><button id="draw" type="button">Draw</button><input id="field" aria-label="Field"></div>
  <div class="pdf-pages" id="pages" style="margin-top:120px">${page(1)}${page(2)}</div>
  <script type="module">
    import { attachPdfDrawing } from "/app/js/pdf-draw.js";
    const pagesEl = document.getElementById("pages");
    const viewer = { pagesEl, pages: [...pagesEl.children].map(el => ({ el })) };
    window.saved = []; window.started = 0; window.failNext = false;
    window.ink = attachPdfDrawing({ viewer, header: document.getElementById("bar"), start: document.getElementById("draw"),
      canSave: () => true, onStart: () => { window.started += 1; },
      onSave: (drawings, comment) => {
        if (window.failNext) { window.failNext = false; throw new Error("Offline"); }
        window.saved.push({ drawings, comment });
      } });
    window.ready = true;
  </script>`;

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM});
  try {
    const p = await browser.newPage({viewport: {width: 900, height: 900}});
    p.setDefaultTimeout(5000);
    const errors = [];
    p.on("pageerror", e => { errors.push(e.message); console.error(e.message); });
    await p.route("**/*", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/") return route.fulfill({contentType: "text/html", body: html});
      if (path.startsWith("/app/")) return route.fulfill({path: web + path.slice(4)});
      return route.abort();
    });
    await p.goto("http://localhost/");
    await p.waitForFunction(() => window.ready);
    const box = async n => p.locator(`.pdf-page[data-page="${n}"]`).boundingBox();
    const saved = () => p.evaluate(() => window.saved);
    const tools = () => p.locator(".ink-tools").isVisible();
    const drag = async (from, to) => {
      await p.mouse.move(from[0], from[1]);
      await p.mouse.down();
      await p.mouse.move(to[0], to[1], {steps: 10});
      await p.mouse.up();
    };
    const quiet = () => p.waitForTimeout(100);
    const one = await box(1), two = await box(2);
    await p.mouse.click(880, 880);

    // A tap is Draw: the tools come up. Strokes on two pages, then a tap: Save (one drawing a page) and
    // drawing ends.
    await p.keyboard.press("Shift");
    await p.locator(".ink-tools").waitFor();
    assert.equal(await p.locator("#bar").isHidden(), true);
    assert.equal(await p.evaluate(() => window.started), 1);
    await drag([one.x + 100, one.y + 150], [one.x + 300, one.y + 200]);
    await drag([two.x + 100, two.y + 100], [two.x + 200, two.y + 120]);
    assert.deepEqual(await saved(), []);
    await p.keyboard.press("Shift");
    let all = await saved();
    assert.equal(all.length, 1);
    assert.deepEqual(all[0].drawings.map(d => [d.page, d.strokes.length]), [[1, 1], [2, 1]]);
    const [x, y] = all[0].drawings[0].strokes[0].points[0];
    assert.ok(Math.abs(x - 100 / 600) < 0.01 && Math.abs(y - 150 / 300) < 0.01, `first point ${x},${y}`);
    assert.equal(await tools(), false);
    assert.equal(await p.locator("#bar").isVisible(), true);
    assert.equal(await p.locator(".pdf-ink").count(), 0);
    console.log("A Shift tap starts drawing; the next saves it, one drawing a page, and ends drawing.");

    // Two taps with nothing drawn: drawing starts and ends, nothing saved.
    await p.keyboard.press("Shift");
    await p.locator(".ink-tools").waitFor();
    await p.keyboard.press("Shift");
    await p.locator(".ink-tools").waitFor({state: "hidden"});
    assert.equal((await saved()).length, 1);
    console.log("A tap with nothing drawn ends drawing.");

    // Shift held past a tap, Shift with a key, Shift with a click: plain Shift.
    await p.keyboard.down("Shift"); await p.waitForTimeout(900); await p.keyboard.up("Shift"); await quiet();
    assert.equal(await tools(), false);
    await p.keyboard.down("Shift"); await p.keyboard.press("ArrowRight"); await p.keyboard.up("Shift"); await quiet();
    assert.equal(await tools(), false);
    const words = await p.locator('.pdf-page[data-page="1"] span').boundingBox();
    await p.evaluate(() => {
      const text = document.querySelector('.pdf-page[data-page="1"] span').firstChild;
      const range = document.createRange();
      range.setStart(text, 0);
      range.collapse(true);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
    });
    await p.keyboard.down("Shift");
    await p.mouse.click(words.x + 150, words.y + words.height / 2);
    await p.keyboard.up("Shift"); await quiet();
    assert.equal(await tools(), false);
    const selected = await p.evaluate(() => getSelection().toString());
    assert.ok(selected.length > 8 && "Words on page 1".startsWith(selected.slice(0, 8)), `selected "${selected}"`);
    console.log("Shift held, with a key or with a click stays plain Shift (a click with it extends the selection).");

    // In a field Shift is the text's; with a dialog or another view in front, the taps are not the viewer's.
    await p.locator("#field").click();
    await p.keyboard.press("Shift"); await quiet();
    assert.equal(await tools(), false);
    await p.mouse.click(880, 880);
    await p.evaluate(() => document.body.append(Object.assign(document.createElement("dialog"), { id: "dlg", open: true })));
    await p.keyboard.press("Shift"); await quiet();
    assert.equal(await tools(), false);
    await p.evaluate(() => document.getElementById("dlg").remove());
    await p.evaluate(() => {
      const over = document.createElement("div");
      over.id = "over";
      over.style.cssText = "position:fixed;inset:0;background:#fff;z-index:50";
      document.body.append(over);
    });
    await p.keyboard.press("Shift"); await quiet();
    assert.equal(await tools(), false);
    await p.evaluate(() => document.getElementById("over").remove());
    console.log("In a field, under a dialog or under another view a tap does nothing here.");

    // Escape drops a drawing begun with a tap.
    await p.keyboard.press("Shift");
    await p.locator(".ink-tools").waitFor();
    await drag([one.x + 100, one.y + 150], [one.x + 300, one.y + 200]);
    await p.keyboard.press("Escape");
    await p.locator(".ink-tools").waitFor({state: "hidden"});
    assert.equal(await p.locator(".pdf-ink polyline, .pdf-ink path").count(), 0);
    assert.equal((await saved()).length, 1);

    // Begun with Draw, a tap saves it too.
    await p.locator("#draw").click();
    await drag([one.x + 100, one.y + 150], [one.x + 300, one.y + 200]);
    await p.keyboard.press("Shift");
    assert.equal((await saved()).length, 2);
    assert.equal(await tools(), false);
    console.log("Escape drops it; a drawing begun with Draw is saved by a tap as by Save.");

    // Not saved (offline): the drawing stays, with the tools, and the next tap tries again.
    await p.evaluate(() => { window.failNext = true; });
    await p.keyboard.press("Shift");
    await drag([one.x + 100, one.y + 150], [one.x + 300, one.y + 200]);
    await p.keyboard.press("Shift");
    await p.locator(".toast").getByText("Offline").waitFor();
    assert.equal((await saved()).length, 2);
    assert.equal(await tools(), true);
    await p.keyboard.press("Shift");
    all = await saved();
    assert.equal(all.length, 3);
    assert.deepEqual(all[2].drawings.map(d => [d.page, d.strokes.length]), [[1, 1]]);
    assert.equal(await tools(), false);
    console.log("A drawing that could not be saved stays, with the tools; the next tap saves it.");
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });

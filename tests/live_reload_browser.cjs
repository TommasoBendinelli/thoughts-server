// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Run with playwright-core and a local Chromium. All network traffic is mocked.
// A live page that keeps its view in its address (?env=, #tab, a pushed path) comes back as the reader left
// it, at the same scroll position, after the view's Reload and after a refresh of Thoughts Web.
const {chromium} = require("playwright-core");
const assert = require("node:assert/strict");
const root = "src/thoughts_server";
const web = root + "/web";
const mock = { path:"demo/story.html", folder:"demo", title:"Reload test", sha256:"a".repeat(64) };
const page = `<!doctype html>
  <head><script src="/live/abc/bridge.js"></script><style>body{margin:0}main{height:4000px}</style></head>
  <body><main><h1 id="env"></h1><p id="tab"></p></main>
  <script>
    const env = new URLSearchParams(location.search).get("env") || "Gearbox";
    document.getElementById("env").textContent = "env " + env;
    document.getElementById("tab").textContent = "tab " + (location.hash || "#results");
  </script></body>`;
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROMIUM});
  try {
    const p = await browser.newPage({viewport:{width:1000,height:600}});
    p.setDefaultTimeout(5000);
    const errors = [];
    p.on("pageerror", e => { errors.push(e.message); console.error(e.message); });
    const views = [];
    await p.route("**/*", route => {
      const req = route.request(), url = new URL(req.url()), path = url.pathname;
      const json = obj => route.fulfill({json:obj});
      if (path === "/") return route.fulfill({contentType:"text/html", body:`<!doctype html>
        <link rel="stylesheet" href="/app/app.css"><div id="toasts" class="toasts"></div>
        <script type="module">
          import {session} from "/app/js/api.js";
          import {libraryData} from "/app/js/library-data.js";
          import {takeAddressFromLink, openPendingAddress, openLiveView} from "/app/js/live-view.js";
          session.set({token:"test",device_id:"browser-test"});
          window.openPage = () => openLiveView("https://demo.test/");
          libraryData.loadedAt = Date.now();
          takeAddressFromLink();
          await openPendingAddress();
          window.started = true;
        </script>`});
      if (path.startsWith("/app/")) return route.fulfill({path:web+path.slice(4)});
      if (path === "/v1/health") return json({capabilities:["live_page_views_v1"]});
      if (path === "/v1/live-pages/view") {
        const request = req.postDataJSON(), address = new URL(request.url);
        views.push(request);
        // As the server's view_path: the address's path and query inside the view, then its fragment.
        return json({page:mock, open:`/live/view${views.length}${address.pathname}${address.search}${address.hash}`});
      }
      if (path === "/live/abc/bridge.js") return route.fulfill({path:root+"/live_page_bridge.js"});
      if (/^\/live\/view\d+\//.test(path)) return route.fulfill({contentType:"text/html",
        headers:{"Content-Security-Policy":"sandbox allow-scripts; frame-ancestors 'self'"}, body:page});
      return route.abort();
    });
    const frame = () => p.frames().find(f => /\/live\/view\d+\//.test(f.url()));
    const shows = async (env, tab) => {
      await p.frameLocator("iframe").getByText("env " + env, {exact:true}).waitFor();
      await p.frameLocator("iframe").getByText("tab " + tab, {exact:true}).waitFor();
    };
    const live = () => p.evaluate(() => new URLSearchParams(location.hash.split("?")[1]).get("live"));
    const scrolledTo = y => frame().waitForFunction(y => Math.abs(scrollY - y) < 2, y);

    await p.goto("http://localhost/#/library");
    await p.waitForFunction(() => window.started);
    await p.evaluate(() => window.openPage());
    await shows("Gearbox", "#results");

    // The page changes its query (a select that sets location.search), then its tab with replaceState.
    await frame().evaluate(() => { location.search = "?env=Wing&task=det"; });
    await shows("Wing", "#results");
    await p.waitForFunction(() => location.hash.includes("live=https%3A%2F%2Fdemo.test%2F%3Fenv%3DWing%26task%3Ddet"));
    await frame().evaluate(() => history.replaceState(null, "", "?env=Wing&task=det#agents"));
    await p.waitForFunction(() => location.hash.includes("%23agents"));
    assert.equal(await live(), "https://demo.test/?env=Wing&task=det#agents");
    assert.equal(await p.getByRole("link", {name:"Open directly"}).getAttribute("href"), "https://demo.test/?env=Wing&task=det#agents");
    console.log("The app's route follows the page's query and its replaceState #fragment.");

    // Only addresses of the page's own site are kept.
    await frame().evaluate(() => parent.postMessage({thoughtsLivePage:1, type:"place", place:"//elsewhere.test/x"}, "*"));
    await frame().evaluate(() => parent.postMessage({thoughtsLivePage:1, type:"place", place:"https://elsewhere.test/x"}, "*"));
    await p.waitForTimeout(100);
    assert.equal(await live(), "https://demo.test/?env=Wing&task=det#agents");

    // Reload: a fresh view of the same place, scrolled back.
    await frame().evaluate(() => scrollTo(0, 1500));
    await p.waitForTimeout(400);
    await p.getByRole("button", {name:"Reload", exact:true}).click();
    await p.waitForFunction(() => document.querySelector("iframe").src.includes("/live/view2/"));
    await shows("Wing", "#agents");
    assert.equal(views[1].url, "https://demo.test/?env=Wing&task=det#agents");
    assert.equal(views[1].path, "demo/story.html");
    await scrolledTo(1500);
    console.log("Reload opens the page with its query and #fragment and scrolls back.");

    // A path the page pushes at its own root stays inside the view.
    await frame().evaluate(() => history.pushState(null, "", "/envs/?env=Pump#data"));
    assert.match(frame().url(), /\/live\/view2\/envs\/\?env=Pump#data$/);
    await p.waitForFunction(() => location.hash.includes("live=https%3A%2F%2Fdemo.test%2Fenvs%2F%3Fenv%3DPump%23data"));
    await frame().evaluate(() => history.back());
    await p.waitForFunction(() => location.hash.includes("live=https%3A%2F%2Fdemo.test%2F%3Fenv%3DWing%26task%3Ddet%23agents"));
    console.log("pushState and Back are followed; a root path stays in the view.");

    // A refresh of Thoughts Web: the same place, scrolled back.
    await frame().evaluate(() => scrollTo(0, 2200));
    await p.waitForTimeout(400);
    await p.reload();
    await p.waitForFunction(() => window.started);
    await shows("Wing", "#agents");
    assert.equal(views.at(-1).url, "https://demo.test/?env=Wing&task=det#agents");
    assert.equal(views.at(-1).path, "demo/story.html");
    await scrolledTo(2200);
    console.log("A refresh of Thoughts Web reopens the page there and scrolls back.");

    // A link to the page (not a refresh) opens it at the top.
    await p.goto("http://localhost/?url=" + encodeURIComponent("https://demo.test/?env=Wing&task=det#agents"));
    await p.waitForFunction(() => window.started);
    await shows("Wing", "#agents");
    await p.waitForTimeout(300);
    assert.equal(await frame().evaluate(() => scrollY), 0);
    console.log("A link opens at the top.");

    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });

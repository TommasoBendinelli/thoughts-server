// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Thoughts: the one script a live page gets when it is shown through the Thoughts server
// (protocol/html-live-pages.md 6). It runs first, in the page's sealed-off (opaque) origin, and does
// three things:
//  1. Addresses the page asks for at its own root ("/data.json") or at its own site
//     ("https://its.site/data.json") stay inside this view ("/live/<view>/data.json").
//  2. It tells Thoughts Web, the frame around the page, what text is selected (the text, 32 characters
//     before and after it, where it is, and location.hash), so Thoughts Web can offer Like, Dislike,
//     Question and Comment.
//  3. It reports the scroll position and renders a picture of the page for drawings, and tells Thoughts
//     Web of a Shift tap heard here (Shift pressed and let go on its own, quickly), which starts or saves
//     a drawing as one heard by Thoughts Web does (web/js/shift-tap.js).
//  4. It tells Thoughts Web where the page is (its path, query and #fragment), so a Reload or a refresh of
//     Thoughts Web opens the page there again, at the same scroll position: a page that keeps its view in
//     its address (?env=…, #tab) comes back as the reader left it.
(() => {
  "use strict";
  const script = document.currentScript;
  const match = /^\/live\/[A-Za-z0-9_-]+\//.exec(location.pathname);
  if (!match) return;
  const base = match[0];
  const site = (script && script.dataset && script.dataset.origin) || "";
  const thoughts = new URL(location.href).origin;

  function inside(value) {
    if (typeof value !== "string") return value;
    if (value.startsWith("/") && !value.startsWith("//") && !value.startsWith(base)) return base + value.slice(1);
    if (site && (value === site || value.startsWith(site + "/") || value.startsWith(site + "?") || value.startsWith(site + "#"))) {
      const rest = value.slice(site.length).replace(/^\//, "");
      return base + rest;
    }
    return value;
  }

  const originalFetch = window.fetch;
  if (originalFetch) {
    window.fetch = function (input, init) {
      if (typeof input === "string") input = inside(input);
      else if (input instanceof URL) input = inside(input.href);
      return originalFetch.call(this, input, init);
    };
  }
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    return open.call(this, method, typeof url === "string" ? inside(url) : url instanceof URL ? inside(url.href) : url, ...rest);
  };
  if (window.EventSource) {
    const Source = window.EventSource;
    window.EventSource = function (url, options) { return new Source(typeof url === "string" ? inside(url) : url, options); };
    window.EventSource.prototype = Source.prototype;
  }
  if (navigator.sendBeacon) {
    const beacon = navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon = (url, data) => beacon(typeof url === "string" ? inside(url) : url, data);
  }

  // Where the page is, in its own site's terms: "envs/?env=Wing#agents" for /live/<view>/envs/?env=Wing#agents.
  const place = () => (location.pathname.startsWith(base) ? location.pathname.slice(base.length) + location.search + location.hash : null);
  let reportPlace = () => {};
  // history.pushState/replaceState change the address without loading a page: report them, and keep an
  // address the page gives at its own root or site inside this view, as for fetch.
  for (const name of ["pushState", "replaceState"]) {
    const original = history[name];
    if (typeof original !== "function") continue;
    history[name] = function (state, unused, url) {
      const result = arguments.length > 2 && url != null
        ? original.call(this, state, unused, typeof url === "string" ? inside(url) : url instanceof URL ? inside(url.href) : url)
        : original.apply(this, arguments);
      reportPlace();
      return result;
    };
  }

  if (window.parent === window) return;
  const send = (message) => { try { window.parent.postMessage({ thoughtsLivePage: 1, ...message }, thoughts); } catch (_) { /* gone */ } };
  let lastPlace = place();
  reportPlace = () => {
    const now = place();
    if (now === null || now === lastPlace) return;
    lastPlace = now;
    send({ type: "place", place: now, hash: location.hash || "" });
  };
  window.addEventListener("popstate", reportPlace);
  window.addEventListener("hashchange", reportPlace);

  // Back where the reader was, after a Reload or a refresh of Thoughts Web (the parent's `restore`). The page
  // may still be filling in (data it loads, tables it draws), so the position is applied again each time the
  // page grows, until the reader scrolls, clicks or types, or for ten seconds.
  let restoring = null;
  function restore() {
    if (!restoring) return;
    if (Date.now() > restoring.until) { restoring = null; return; }
    window.scrollTo({ left: restoring.x, top: restoring.y, behavior: "instant" });
  }
  for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) {
    window.addEventListener(type, (event) => { if (event.isTrusted) restoring = null; }, { capture: true, passive: true });
  }

  // Up to 32 characters of the page's text before or after the selection, without its scripts and styles.
  function around(range, before) {
    try {
      const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT, {
        acceptNode: (node) => (node.parentElement && node.parentElement.closest("script,style,noscript,template")
          ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
      });
      let text = "";
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (before) {
          if (node === range.startContainer) { text += node.data.slice(0, range.startOffset); break; }
          if (range.comparePoint(node, node.length) >= 0) break;
          text = (text + node.data).slice(-64);
        } else if (node === range.endContainer) {
          text += node.data.slice(range.endOffset);
        } else if (range.comparePoint(node, 0) > 0) {
          text += node.data;
        }
        if (!before && text.length >= 32) break;
      }
      return before ? text.slice(-32) : text.slice(0, 32);
    } catch (_) { return ""; }
  }

  // Only geometry leaves the frame while drawing. The parent's ink, saved feedback and
  // credentials never enter this document. Render the requested band on demand for Save.
  function geometry() {
    const root = document.documentElement;
    return { x: scrollX, y: scrollY, width: Math.max(innerWidth, root.scrollWidth),
      height: Math.max(innerHeight, root.scrollHeight) };
  }
  const reportPosition = () => send({ type: "position", ...geometry() });

  // A Shift tap while the page has the keys (the same rule as web/js/shift-tap.js).
  let shiftDownAt = 0;
  window.addEventListener("keydown", (event) => {
    if (!event.isTrusted) return;
    if (event.key !== "Shift" || event.ctrlKey || event.altKey || event.metaKey) { shiftDownAt = 0; return; }
    if (event.repeat) return;
    const focused = document.activeElement;
    shiftDownAt = focused && (focused.isContentEditable || /^(input|textarea|select)$/i.test(focused.localName || ""))
      ? 0 : performance.now();
  }, true);
  window.addEventListener("keyup", (event) => {
    if (!event.isTrusted || event.key !== "Shift" || !shiftDownAt) return;
    const quick = performance.now() - shiftDownAt <= 800;
    shiftDownAt = 0;
    if (quick) send({ type: "shiftTap" });
  }, true);
  window.addEventListener("pointerdown", () => { shiftDownAt = 0; }, true);
  window.addEventListener("wheel", () => { shiftDownAt = 0; }, { capture: true, passive: true });
  window.addEventListener("scroll", reportPosition, { passive: true });
  window.addEventListener("resize", reportPosition);
  window.addEventListener("load", () => { restore(); reportPosition(); });
  new ResizeObserver(() => { restore(); reportPosition(); }).observe(document.documentElement);

  // A browser cannot screenshot a cross-origin frame. Render a detached copy here,
  // under the page's own sandbox. SVG image mode disables scripts and network loads.
  async function snapshot({ id, top, height, width, scale }) {
    const root = document.documentElement;
    const copy = root.cloneNode(true);
    const originals = root.querySelectorAll("canvas,img,input,textarea,select");
    copy.querySelectorAll("canvas,img,input,textarea,select").forEach((node, index) => {
      const source = originals[index];
      if (node.matches("select")) {
        for (const option of node.options) option.toggleAttribute("selected", option.index === source.selectedIndex);
      } else if (node.matches("input,textarea")) {
        // Do not include private form entries in the picture.
        node.removeAttribute("value");
        node.textContent = "";
      } else {
        const image = document.createElement("img");
        image.style.cssText = source.style.cssText;
        image.className = source.className;
        image.width = source.clientWidth;
        image.height = source.clientHeight;
        try {
          let canvas = source;
          if (node.matches("img")) {
            canvas = document.createElement("canvas");
            canvas.width = source.naturalWidth;
            canvas.height = source.naturalHeight;
            canvas.getContext("2d").drawImage(source, 0, 0);
          }
          image.src = canvas.toDataURL();
        } catch (_) { /* cross-origin image: keep its space */ }
        node.replaceWith(image);
      }
    });
    copy.querySelectorAll("script,iframe,object,embed,link,base,meta,noscript,style").forEach(node => node.remove());
    const style = document.createElement("style");
    for (const sheet of document.styleSheets) {
      if (sheet.disabled) continue;
      try {
        const rules = Array.from(sheet.cssRules, rule => rule.cssText).join("\n");
        style.textContent += sheet.media.mediaText ? `@media ${sheet.media.mediaText}{${rules}}` : rules;
      } catch (_) { /* external stylesheet unavailable to the sandbox */ }
    }
    copy.querySelector("head")?.append(style);
    copy.style.width = root.clientWidth + "px";
    copy.style.height = root.clientHeight + "px";
    copy.style.overflow = "visible";
    const html = new XMLSerializer().serializeToString(copy);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">
      <foreignObject y="${-top}" width="${width}" height="${geometry().height}">${html}</foreignObject></svg>`;
    const picture = new Image();
    picture.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
    await picture.decode();
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(picture, 0, 0, canvas.width, canvas.height);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    window.parent.postMessage({ thoughtsLivePage: 1, type: "snapshot", id, pixels }, thoughts, [pixels.buffer]);
  }
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.origin !== thoughts || event.data?.thoughtsLivePage !== 1) return;
    const data = event.data;
    if (data.type === "scroll") window.scrollBy({ left: data.dx, top: data.dy, behavior: "instant" });
    if (data.type === "position") reportPosition();
    if (data.type === "restore" && Number.isFinite(data.x) && Number.isFinite(data.y)) {
      restoring = { x: Math.max(0, data.x), y: Math.max(0, data.y), until: Date.now() + 10000 };
      restore();
    }
    if (data.type === "snapshot") snapshot(data).catch(() => send({ type: "snapshot", id: data.id }));
  });

  let last = "";
  let timer = 0;
  function report() {
    timer = 0;
    const selection = document.getSelection();
    const text = selection && selection.rangeCount && !selection.isCollapsed ? selection.toString() : "";
    if (!text.trim()) {
      if (last) { last = ""; send({ type: "selection", text: "" }); }
      return;
    }
    const range = selection.getRangeAt(0);
    const box = range.getBoundingClientRect();
    last = text;
    send({
      type: "selection",
      text: text.slice(0, 4000),
      prefix: around(range, true),
      suffix: around(range, false),
      hash: location.hash || "",
      rect: { left: box.left, top: box.top, width: box.width, height: box.height },
    });
  }
  const soon = () => { if (!timer) timer = setTimeout(report, 120); };
  document.addEventListener("selectionchange", soon);
  document.addEventListener("mouseup", soon, true);
  document.addEventListener("keyup", soon, true);
  window.addEventListener("scroll", () => { if (last) soon(); }, { passive: true, capture: true });
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || event.origin !== thoughts) return;
    if (event.data && event.data.thoughtsLivePage === 1 && event.data.type === "clear") {
      last = "";
      try { document.getSelection().removeAllRanges(); } catch (_) { /* nothing selected */ }
    }
  });
  send({ type: "ready", hash: location.hash || "", place: lastPlace, title: document.title || "" });
})();

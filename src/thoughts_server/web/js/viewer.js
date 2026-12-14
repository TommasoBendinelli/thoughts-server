// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// A PDF viewer on PDF.js 4.10 (vendored): canvas pages with a text layer, fitted to the page
// width, rendered lazily as they come near the screen and released again far away, so long PDFs
// stay light. Overlays (review card answer areas, masks, feedback highlights) and the page's links
// (web links, and thoughts-html: links to a folder's HTML pages) are positioned in fractions of the
// page, so they follow every zoom without being redrawn.

import { getBytes } from "./api.js";
import { h } from "./dom.js";
import { inkSvg } from "./ink.js";

let pdfjsPromise = null;
function loadPdfjs() {
  pdfjsPromise ??= import("../vendor/pdfjs/pdf.mjs").then((pdfjs) => {
    pdfjs.GlobalWorkerOptions.workerSrc = new URL("../vendor/pdfjs/pdf.worker.mjs", import.meta.url).href;
    return pdfjs;
  });
  return pdfjsPromise;
}

// ---------- PDF bytes: GET /v1/objects/{sha256} with the token, a few kept in memory ----------

const byteCache = new Map(); // sha256 -> Promise<Uint8Array>
const CACHE_LIMIT_BYTES = 160 * 1024 * 1024;
const cacheSizes = new Map();

export function pdfBytes(sha256, onProgress) {
  const key = String(sha256).toLowerCase();
  if (byteCache.has(key)) {
    const hit = byteCache.get(key);
    byteCache.delete(key);
    byteCache.set(key, hit); // most recently used last
    return hit;
  }
  const pending = getBytes(`/v1/objects/${key}`, { onProgress }).then((bytes) => {
    cacheSizes.set(key, bytes.byteLength);
    let total = [...cacheSizes.values()].reduce((a, b) => a + b, 0);
    for (const old of byteCache.keys()) {
      if (total <= CACHE_LIMIT_BYTES || old === key) continue;
      total -= cacheSizes.get(old) || 0;
      byteCache.delete(old);
      cacheSizes.delete(old);
    }
    return bytes;
  });
  pending.catch(() => { byteCache.delete(key); cacheSizes.delete(key); });
  byteCache.set(key, pending);
  return pending;
}

export function forgetPdfs() { byteCache.clear(); cacheSizes.clear(); }

// ---------- The viewer ----------

const MAX_RENDERED_PAGES = 10;
const MAX_CANVAS_PIXELS = 16 * 1024 * 1024;
const MAX_PAGE_CSS_WIDTH = 940;

export class PdfViewer {
  /**
   * host: the element the pages go into (the window scrolls).
   * options.stickyOffset(): CSS px covered by sticky bars at the top (for scrolling to a page).
   * options.onPageChange(page): the 1-based page at the middle of the screen changed.
   * options.onSelection(selection | null): text selected inside a page (see selectionInfo()).
   * options.onLink(href, event): a thoughts-html: link of a page was clicked (web links open in a new tab).
   */
  constructor(host, options = {}) {
    this.host = host;
    this.options = options;
    this.pagesEl = h("div", { class: "pdf-pages" });
    host.append(this.pagesEl);
    this.pages = [];
    this.zoom = 1;
    this.pdf = null;
    this.destroyed = false;
    this.overlays = [];
    this.currentPage = 1;
    this.queue = [];
    this.rendering = 0;
    this.renderedOrder = [];
    this.onScroll = () => {
      if (this.scrollFrame) return;
      this.scrollFrame = requestAnimationFrame(() => { this.scrollFrame = 0; this.trackPage(); });
    };
    window.addEventListener("scroll", this.onScroll, { passive: true });
    this.resizeObserver = new ResizeObserver(() => this.relayout());
    this.resizeObserver.observe(this.pagesEl);
    this.onSelectionChange = () => this.reportSelection();
    document.addEventListener("selectionchange", this.onSelectionChange);
  }

  /** Opens PDF bytes (a copy is handed to PDF.js, so the caller's bytes stay usable). */
  async open(bytes) {
    const pdfjs = await loadPdfjs();
    this.pdfjs = pdfjs;
    const task = pdfjs.getDocument({
      data: bytes.slice(),
      isEvalSupported: false,
      enableXfa: false,
      useSystemFonts: true,
      verbosity: 0,
    });
    this.loadingTask = task;
    const pdf = await task.promise;
    if (this.destroyed) { pdf.destroy(); return null; }
    this.pdf = pdf;
    const first = await pdf.getPage(1);
    const base = first.getViewport({ scale: 1 });
    this.pages = [];
    for (let index = 0; index < pdf.numPages; index++) {
      const el = h("div", { class: "pdf-page", dataset: { page: String(index + 1) }, "aria-label": `Page ${index + 1}` },
        h("div", { class: "page-loading", "aria-hidden": "true" }, `Page ${index + 1}`),
        h("div", { class: "overlay-layer" }),
        h("span", { class: "page-label", "aria-hidden": "true" }, String(index + 1)));
      this.pages.push({ index, el, width: base.width, height: base.height, sized: index === 0, rendered: false, task: null, scale: 0 });
      this.pagesEl.append(el);
    }
    this.pages[0].proxy = first;
    this.layout();
    this.observer = new IntersectionObserver((entries) => this.onIntersect(entries), { rootMargin: "120% 0px" });
    for (const page of this.pages) this.observer.observe(page.el);
    this.drawOverlays();
    this.sizeRemainingPages();
    return pdf;
  }

  get numPages() { return this.pages.length; }

  fitScale(page) {
    const available = Math.max(200, this.pagesEl.clientWidth - (window.innerWidth <= 560 ? 16 : 32));
    return Math.min(available, MAX_PAGE_CSS_WIDTH) / page.width;
  }

  /** One scale for the document (from page 1) keeps every page the same zoom, like a reader. */
  get scale() { return this.pages.length ? this.fitScale(this.pages[0]) * this.zoom : 1; }

  layout() {
    const scale = this.scale;
    this.lastLayoutWidth = this.pagesEl.clientWidth;
    for (const page of this.pages) {
      page.el.style.width = `${Math.floor(page.width * scale)}px`;
      page.el.style.height = `${Math.floor(page.height * scale)}px`;
      page.el.style.setProperty("--scale-factor", String(scale));
    }
  }

  relayout() {
    if (!this.pages.length || this.destroyed) return;
    if (Math.abs(this.pagesEl.clientWidth - (this.lastLayoutWidth || 0)) < 2) return;
    const anchor = this.anchor();
    this.layout();
    this.rerenderVisible();
    this.restore(anchor);
  }

  setZoom(zoom) {
    const anchor = this.anchor();
    this.zoom = Math.max(0.5, Math.min(3, zoom));
    this.layout();
    this.rerenderVisible();
    this.restore(anchor);
  }

  /** Which page, and how far down it, is just under the sticky bars: kept across a re-layout. */
  anchor() {
    const line = (this.options.stickyOffset?.() || 0) + 12;
    for (const page of this.pages) {
      const rect = page.el.getBoundingClientRect();
      if (rect.bottom > line) return { page: page.index + 1, fraction: Math.max(0, (line - rect.top) / rect.height) };
    }
    return { page: this.currentPage, fraction: 0 };
  }

  restore(anchor) {
    this.scrollToPage(anchor.page, { fraction: anchor.fraction, behavior: "instant" });
  }

  /** Page sizes of a mixed-size PDF, read in the background (only the page dictionaries). */
  async sizeRemainingPages() {
    if (!this.pdf || this.pages.length > 3000) return;
    for (const page of this.pages) {
      if (this.destroyed) return;
      if (page.sized) continue;
      try {
        const proxy = page.proxy || await this.pdf.getPage(page.index + 1);
        page.proxy = proxy;
        this.applySize(page, proxy.getViewport({ scale: 1 }));
      } catch { return; }
    }
  }

  applySize(page, viewport) {
    page.sized = true;
    if (Math.abs(viewport.width - page.width) < 0.5 && Math.abs(viewport.height - page.height) < 0.5) return;
    page.width = viewport.width;
    page.height = viewport.height;
    const scale = this.scale;
    page.el.style.width = `${Math.floor(page.width * scale)}px`;
    page.el.style.height = `${Math.floor(page.height * scale)}px`;
    if (page.rendered) this.release(page);
  }

  onIntersect(entries) {
    for (const entry of entries) {
      const page = this.pages[Number(entry.target.dataset.page) - 1];
      if (!page) continue;
      page.near = entry.isIntersecting;
      if (entry.isIntersecting && (!page.rendered || page.scale !== this.scale)) this.enqueue(page);
    }
    this.pump();
  }

  enqueue(page) {
    if (!this.queue.includes(page)) this.queue.push(page);
  }

  rerenderVisible() {
    for (const page of this.pages) {
      if (page.near) this.enqueue(page);
      else if (page.rendered) this.release(page);
    }
    this.pump();
  }

  pump() {
    // Nearest to the current page first.
    this.queue.sort((a, b) => Math.abs(a.index + 1 - this.currentPage) - Math.abs(b.index + 1 - this.currentPage));
    while (this.rendering < 2 && this.queue.length) {
      const page = this.queue.shift();
      if (!page.near && page.rendered) continue;
      this.rendering++;
      this.renderPage(page).finally(() => { this.rendering--; this.pump(); });
    }
  }

  async renderPage(page) {
    if (this.destroyed || !this.pdf) return;
    const scale = this.scale;
    if (page.rendered && page.scale === scale) return;
    page.task?.cancel();
    page.textLayer?.cancel();
    let proxy;
    try {
      proxy = page.proxy || await this.pdf.getPage(page.index + 1);
    } catch { return; }
    page.proxy = proxy;
    if (!page.sized) this.applySize(page, proxy.getViewport({ scale: 1 }));
    const viewport = proxy.getViewport({ scale });
    let ratio = Math.min(window.devicePixelRatio || 1, 2);
    if (viewport.width * viewport.height * ratio * ratio > MAX_CANVAS_PIXELS) {
      ratio = Math.sqrt(MAX_CANVAS_PIXELS / (viewport.width * viewport.height));
    }
    const canvas = h("canvas", { "aria-hidden": "true" });
    canvas.width = Math.floor(viewport.width * ratio);
    canvas.height = Math.floor(viewport.height * ratio);
    const context = canvas.getContext("2d", { alpha: false });
    const task = proxy.render({ canvasContext: context, viewport, transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : null });
    page.task = task;
    try {
      await task.promise;
    } catch (error) {
      if (error?.name !== "RenderingCancelledException") page.el.querySelector(".page-loading")?.replaceChildren("This page could not be shown");
      return;
    } finally {
      if (page.task === task) page.task = null;
    }
    if (this.destroyed) return;
    const textEl = h("div", { class: "textLayer" });
    page.el.querySelector("canvas")?.remove();
    page.el.querySelector(".textLayer")?.remove();
    page.el.querySelector(".page-loading")?.remove();
    page.el.prepend(canvas);
    canvas.after(textEl);
    page.rendered = true;
    page.scale = scale;
    this.renderedOrder = this.renderedOrder.filter((p) => p !== page);
    this.renderedOrder.push(page);
    this.trimRendered();
    this.addLinks(page, proxy);
    try {
      const textLayer = new this.pdfjs.TextLayer({ textContentSource: proxy.streamTextContent(), container: textEl, viewport });
      page.textLayer = textLayer;
      await textLayer.render();
      textEl.append(h("div", { class: "endOfContent" }));
      page.textItems = textLayer.textContentItemsStr;
      this.bindSelection(textEl);
    } catch { /* the page stays visible without selectable text */ }
  }

  /**
   * The page's links, once: its Link annotations with a web address (opened in a new tab) or a
   * thoughts-html: address (handed to options.onLink). Other links (inside the PDF, other schemes)
   * are left out. PDF.js gives an address it does not open itself as unsafeUrl.
   */
  async addLinks(page, proxy) {
    if (page.links) return;
    page.links = true;
    let annotations;
    try {
      annotations = await proxy.getAnnotations({ intent: "display" });
    } catch { return; }
    if (this.destroyed) return;
    const base = proxy.getViewport({ scale: 1 });
    const layer = h("div", { class: "link-layer" });
    for (const annotation of annotations) {
      if (annotation.subtype !== "Link" || !Array.isArray(annotation.rect)) continue;
      const href = annotation.url || annotation.unsafeUrl;
      if (typeof href !== "string") continue;
      const web = /^https?:\/\//i.test(href);
      if (!web && !/^thoughts-html:/i.test(href)) continue;
      const [x1, y1, x2, y2] = base.convertToViewportRectangle(annotation.rect);
      const left = Math.min(x1, x2) / base.width;
      const top = Math.min(y1, y2) / base.height;
      const width = Math.abs(x2 - x1) / base.width;
      const height = Math.abs(y2 - y1) / base.height;
      if (!(width > 0 && height > 0)) continue;
      const label = web ? href : "Open the HTML page";
      const link = h("a", {
        class: "pdf-link", href: web ? href : "#", title: label, "aria-label": label,
        target: web ? "_blank" : null, rel: web ? "noopener noreferrer" : null,
        style: { left: `${left * 100}%`, top: `${top * 100}%`, width: `${width * 100}%`, height: `${height * 100}%` },
      });
      if (!web) {
        link.addEventListener("click", (event) => {
          event.preventDefault();
          this.options.onLink?.(href, event);
        });
      }
      layer.append(link);
    }
    if (layer.childElementCount) page.el.append(layer);
  }

  release(page) {
    page.task?.cancel();
    page.textLayer?.cancel();
    const canvas = page.el.querySelector("canvas");
    if (canvas) { canvas.width = 0; canvas.height = 0; canvas.remove(); }
    page.el.querySelector(".textLayer")?.remove();
    if (!page.el.querySelector(".page-loading")) page.el.prepend(h("div", { class: "page-loading", "aria-hidden": "true" }, `Page ${page.index + 1}`));
    page.rendered = false;
    page.scale = 0;
    page.textLayer = null;
    this.renderedOrder = this.renderedOrder.filter((p) => p !== page);
  }

  trimRendered() {
    while (this.renderedOrder.length > MAX_RENDERED_PAGES) {
      const far = this.renderedOrder.find((p) => !p.near) || null;
      if (!far) break;
      this.release(far);
    }
  }

  trackPage() {
    if (!this.pages.length) return;
    const middle = window.innerHeight / 2;
    // Binary search for the first page whose bottom is below the middle of the screen.
    let low = 0;
    let high = this.pages.length - 1;
    let first = this.pages.length - 1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (this.pages[mid].el.getBoundingClientRect().bottom < middle) low = mid + 1;
      else { first = mid; high = mid - 1; }
    }
    const found = first + 1;
    if (found !== this.currentPage) {
      this.currentPage = found;
      this.options.onPageChange?.(found);
    }
  }

  /** Scrolls so that `fraction` (0 top .. 1 bottom) of page `pageNumber` is just under the bars. */
  scrollToPage(pageNumber, { fraction = 0, behavior = "smooth", margin = 12 } = {}) {
    const page = this.pages[Math.max(0, Math.min(this.pages.length - 1, pageNumber - 1))];
    if (!page) return;
    const offset = (this.options.stickyOffset?.() || 0) + margin;
    const top = page.el.getBoundingClientRect().top + window.scrollY + fraction * page.el.offsetHeight - offset;
    window.scrollTo({ top: Math.max(0, top), behavior });
    this.currentPage = page.index + 1;
    this.options.onPageChange?.(this.currentPage);
  }

  // ---------- Overlays ----------

  /**
   * overlays: [{page (1-based), rect: [left, top, right, bottom] in 0..1, kind: "mask" | "area" |
   * "like" | "dislike" | "question", label?, title?, whole?, onClick?, className?}], or a drawing:
   * {page, strokes: [{points: [[x, y] in 0..1], color?}], title?, onClick?} over the whole page.
   */
  setOverlays(overlays) {
    this.overlays = overlays || [];
    this.drawOverlays();
  }

  drawOverlays() {
    for (const page of this.pages) page.el.querySelector(".overlay-layer")?.replaceChildren();
    for (const overlay of this.overlays) {
      const page = this.pages[overlay.page - 1];
      if (!page) continue;
      if (overlay.strokes) {
        const ink = inkSvg(overlay.strokes, { className: "ov ink", hit: !!overlay.onClick });
        if (overlay.onClick) {
          ink.addEventListener("click", (event) => {
            if (!event.target.classList?.contains("ink-hit")) return;
            event.stopPropagation();
            overlay.onClick(overlay, event.target);
          });
        }
        if (overlay.title) ink.prepend(Object.assign(document.createElementNS("http://www.w3.org/2000/svg", "title"), { textContent: overlay.title }));
        page.el.querySelector(".overlay-layer").append(ink);
        continue;
      }
      const [left, top, right, bottom] = overlay.rect;
      const el = h(overlay.onClick ? "button" : "div", {
        class: `ov ${overlay.kind}${overlay.whole ? " whole" : ""}${overlay.onClick ? " clickable" : ""}${overlay.className ? " " + overlay.className : ""}`,
        title: overlay.title || null,
        "aria-label": overlay.title || overlay.label || null,
        type: overlay.onClick ? "button" : null,
        style: {
          left: `${left * 100}%`, top: `${top * 100}%`,
          width: `${Math.max(0, right - left) * 100}%`, height: `${Math.max(0, bottom - top) * 100}%`,
          ...(overlay.onClick ? { border: "0", padding: "0", font: "inherit" } : {}),
        },
      }, overlay.label || "");
      if (overlay.onClick) el.addEventListener("click", (event) => { event.stopPropagation(); overlay.onClick(overlay, el); });
      page.el.querySelector(".overlay-layer").append(el);
    }
  }

  // ---------- Text selection ----------

  bindSelection(textEl) {
    textEl.addEventListener("pointerdown", () => textEl.classList.add("selecting"));
    const end = () => textEl.classList.remove("selecting");
    textEl.addEventListener("pointerup", end);
    textEl.addEventListener("pointercancel", end);
  }

  reportSelection() {
    if (!this.options.onSelection) return;
    clearTimeout(this.selectionTimer);
    this.selectionTimer = setTimeout(() => this.options.onSelection(this.selectionInfo()), 120);
  }

  /**
   * The selected text inside one page: {page, text, regions: [{page, rect}], rect (client rect of
   * the selection), prefix, suffix}, or null. Regions are one rectangle per line, normalized to
   * the page (top-left origin), in reading order: the protocol's `regions` convention.
   */
  selectionInfo() {
    const selection = document.getSelection();
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) return null;
    const range = selection.getRangeAt(0);
    const node = range.commonAncestorContainer;
    const element = node.nodeType === 1 ? node : node.parentElement;
    const pageEl = element?.closest?.(".pdf-page");
    if (!pageEl || !this.pagesEl.contains(pageEl)) return null;
    const text = selection.toString().replace(/\s+/g, " ").trim();
    if (!text) return null;
    const pageNumber = Number(pageEl.dataset.page);
    const box = pageEl.getBoundingClientRect();
    const rects = [...range.getClientRects()].filter((r) => r.width > 1 && r.height > 1);
    const lines = [];
    for (const r of rects) {
      const line = lines.find((l) => Math.abs(l.top - r.top) < r.height * 0.5 && Math.abs(l.bottom - r.bottom) < r.height * 0.6);
      if (line) {
        line.left = Math.min(line.left, r.left); line.right = Math.max(line.right, r.right);
        line.top = Math.min(line.top, r.top); line.bottom = Math.max(line.bottom, r.bottom);
      } else {
        lines.push({ left: r.left, right: r.right, top: r.top, bottom: r.bottom });
      }
    }
    lines.sort((a, b) => a.top - b.top || a.left - b.left);
    const clamp = (value) => Math.max(0, Math.min(1, value));
    const round = (value) => Math.round(value * 10000) / 10000;
    const regions = lines.map((l) => ({
      page: pageNumber,
      rect: [round(clamp((l.left - box.left) / box.width)), round(clamp((l.top - box.top) / box.height)),
        round(clamp((l.right - box.left) / box.width)), round(clamp((l.bottom - box.top) / box.height))],
    })).filter((r) => r.rect[2] > r.rect[0] && r.rect[3] > r.rect[1]).slice(0, 200);
    if (!regions.length) return null;
    const { prefix, suffix } = this.context(pageEl, range, text);
    return { page: pageNumber, text, regions, rect: range.getBoundingClientRect(), prefix, suffix };
  }

  /** Up to 32 characters of the page's text before and after the selection (RCF §3). */
  context(pageEl, range, text) {
    const layer = pageEl.querySelector(".textLayer");
    if (!layer) return { prefix: "", suffix: "" };
    const before = document.createRange();
    before.setStart(layer, 0);
    before.setEnd(range.startContainer, range.startOffset);
    const after = document.createRange();
    after.setStart(range.endContainer, range.endOffset);
    after.setEnd(layer, layer.childNodes.length);
    // Line ends are <br> elements in the text layer: they count as spaces.
    const plain = (part) => {
      const fragment = part.cloneContents();
      for (const br of fragment.querySelectorAll("br")) br.replaceWith(" ");
      for (const end of fragment.querySelectorAll(".endOfContent")) end.remove();
      return fragment.textContent.replace(/\s+/g, " ");
    };
    const prefix = plain(before).replace(/^\s+/, "");
    const suffix = plain(after).replace(/\s+$/, "");
    return { prefix: prefix.slice(-32).replace(/^\s+/, ""), suffix: suffix.slice(0, 32).replace(/\s+$/, "") };
  }

  destroy() {
    this.destroyed = true;
    window.removeEventListener("scroll", this.onScroll);
    document.removeEventListener("selectionchange", this.onSelectionChange);
    if (this.scrollFrame) cancelAnimationFrame(this.scrollFrame);
    this.observer?.disconnect();
    this.resizeObserver?.disconnect();
    for (const page of this.pages) { page.task?.cancel(); page.textLayer?.cancel(); }
    this.loadingTask?.destroy?.();
    this.pdf?.destroy();
    this.pdf = null;
    this.pages = [];
    this.pagesEl.remove();
  }
}

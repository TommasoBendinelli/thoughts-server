// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Drawing on the pages of a Library PDF (protocol/document-feedback.md 10), with the tools of a web page's
// drawing (live-draw.js): colours, Eraser, Pan, Undo, Clear, Feedback…, Cancel and Save. Strokes are kept in
// their page's normalized coordinates, so zooming while drawing keeps them in place. Save makes one drawing
// record per page (feedback.js saveDrawings); the toolbar takes the viewer bar's place meanwhile.
// A Shift tap (shift-tap.js) is Draw, and the next one Save (or, with nothing drawn, the end of drawing).

import { INK_COLORS, drawingsByPage, inkLine, inkSvg, pointsAttribute, strokeTouches } from "./ink.js";
import { closeMenu, h, openDialog, toast } from "./dom.js";
import { listenForShiftTaps } from "./shift-tap.js";

const button = (label, click, style = "ghost") =>
  h("button", { class: "btn small " + style, type: "button", on: { click } }, label);

/**
 * viewer: the PdfViewer. header: the viewer bar, hidden while drawing. start: the Draw button.
 * canSave(): drawings can be saved (else Draw stays hidden). onStart(): drawing begins.
 * onSave(drawings, comment): [{page, strokes}] to save; comment goes with the first.
 */
export function attachPdfDrawing({ viewer, header, start, canSave, onStart, onSave }) {
  const pagesEl = viewer.pagesEl;
  let active = false;
  let strokes = [];
  let pointer = null;
  let tool = INK_COLORS.Blue;
  let comment = "";
  const history = [];
  const layers = new Map(); // page number → its <svg>

  const pens = Object.entries(INK_COLORS).map(([name, color]) =>
    h("button", { type: "button", class: "ink-color", title: name, "aria-label": name,
      style: { backgroundColor: color }, on: { click: () => select(color) } }));
  const erase = button("Eraser", () => select("erase"));
  const pan = button("Pan", () => select("pan"));
  pan.title = "Scroll the pages with a finger or pen";
  const undo = button("Undo", undoLast);
  const clearAll = button("Clear", () => { remember(); strokes = []; repaint(); });
  const feedback = button("Feedback…", editFeedback);
  feedback.title = "Add feedback to this drawing, or right-click a page";
  const cancel = button("Cancel", () => leave());
  const save = button("Save", finish, "primary");
  const tools = h("div", { class: "viewer-bar ink-tools", role: "toolbar", "aria-label": "Drawing tools", hidden: true },
    pens, erase, pan, undo, clearAll, feedback, h("span", { class: "grow" }), cancel, save);
  header.after(tools);

  function select(value) {
    tool = value;
    pens.forEach((pen, i) => pen.setAttribute("aria-pressed", String(Object.values(INK_COLORS)[i] === tool)));
    erase.setAttribute("aria-pressed", String(tool === "erase"));
    pan.setAttribute("aria-pressed", String(tool === "pan"));
    pagesEl.classList.toggle("erasing", tool === "erase");
    pagesEl.classList.toggle("panning", tool === "pan");
  }

  function layerOf(page) {
    let layer = layers.get(page);
    const el = viewer.pages[page - 1]?.el;
    if (!el) return null;
    if (!layer || !layer.isConnected) {
      layer = inkSvg([], { className: "pdf-ink" });
      el.append(layer);
      layers.set(page, layer);
    }
    return layer;
  }

  function repaint() {
    for (const layer of layers.values()) layer.replaceChildren();
    for (const stroke of strokes) {
      const layer = layerOf(stroke.page);
      if (layer) stroke.line = layer.appendChild(inkLine(stroke));
    }
    buttons();
  }

  function buttons() {
    undo.disabled = !history.length;
    save.disabled = clearAll.disabled = !strokes.length;
    feedback.disabled = !strokes.length && !comment;
  }

  function remember() {
    history.push(strokes.slice());
    if (history.length > 100) history.shift();
  }

  function undoLast() {
    if (!pointer && history.length) { strokes = history.pop(); repaint(); }
  }

  function pageAt(target) {
    const el = target instanceof Element ? target.closest(".pdf-page") : null;
    const page = el && pagesEl.contains(el) ? Number(el.dataset.page) : 0;
    return Number.isInteger(page) && page >= 1 ? { page, el } : null;
  }

  function where(e, el) {
    const box = el.getBoundingClientRect();
    return {
      x: Math.min(1, Math.max(0, (e.clientX - box.left) / box.width)),
      y: Math.min(1, Math.max(0, (e.clientY - box.top) / box.height)),
      width: box.width, height: box.height,
    };
  }

  function eraseAt(e, target) {
    const hit = pageAt(target);
    if (!hit) return;
    const { x, y, width, height } = where(e, hit.el);
    const kept = strokes.filter((s) => s.page !== hit.page || !strokeTouches(s.points, x * width, y * height, width, height));
    if (kept.length === strokes.length) return;
    if (!pointer.changed) remember();
    pointer.changed = true;
    strokes = kept;
    repaint();
  }

  function move(e) {
    if (e.pointerId !== pointer?.id) return;
    if (pointer.tool === "erase") {
      eraseAt(e, document.elementFromPoint(e.clientX, e.clientY));
      return;
    }
    const { x, y, width, height } = where(e, pointer.el);
    const stroke = pointer.stroke;
    const last = stroke.points.at(-1);
    if (last && Math.hypot((x - last[0]) * width, (y - last[1]) * height) < 0.75) return;
    if (stroke.points.length >= 5000) stroke.points = stroke.points.filter((_, i) => i % 2 === 0);
    stroke.points.push([x, y]);
    stroke.line?.setAttribute("points", pointsAttribute(stroke.points));
  }

  const onDown = (e) => {
    if (!active || pointer || e.button !== 0 || tool === "pan") return;
    if (e.pointerType === "mouse" && e.ctrlKey) return; // macOS Control-click is a right click
    const hit = pageAt(e.target);
    if (!hit) return;
    e.preventDefault();
    pointer = { id: e.pointerId, tool, el: hit.el, page: hit.page };
    pagesEl.setPointerCapture(e.pointerId);
    if (tool === "erase") { eraseAt(e, e.target); return; }
    if (strokes.length >= 1000) { toast("Save this drawing before adding more strokes."); pointer = null; return; }
    remember();
    pointer.stroke = { page: hit.page, color: tool, points: [] };
    strokes.push(pointer.stroke);
    const layer = layerOf(hit.page);
    if (layer) pointer.stroke.line = layer.appendChild(inkLine(pointer.stroke));
    move(e);
    buttons();
  };
  const onUp = (e) => { move(e); if (e.pointerId === pointer?.id) pointer = null; };
  const onLost = (e) => { if (e.pointerId === pointer?.id) pointer = null; };
  const onMenu = (e) => {
    if (!active || !pageAt(e.target)) return;
    e.preventDefault();
    editFeedback();
  };
  const onKey = (e) => {
    if (!active) return;
    if (e.key === "Escape") { e.preventDefault(); leave(); }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); undoLast(); }
  };
  pagesEl.addEventListener("pointerdown", onDown);
  pagesEl.addEventListener("pointermove", move);
  pagesEl.addEventListener("pointerup", onUp);
  pagesEl.addEventListener("pointercancel", onUp);
  pagesEl.addEventListener("lostpointercapture", onLost);
  pagesEl.addEventListener("contextmenu", onMenu);
  document.addEventListener("keydown", onKey);

  // Only the viewer in front: a live page opened over it, or a dialog, keeps the taps.
  function inFront() {
    if (document.querySelector("dialog[open]")) return false;
    const box = pagesEl.getBoundingClientRect();
    const top = Math.max(box.top, 0), bottom = Math.min(box.bottom, innerHeight);
    if (!box.width || bottom <= top) return false;
    const x = Math.min(Math.max(box.left + box.width / 2, 0), innerWidth - 1);
    const at = document.elementFromPoint(x, (top + bottom) / 2);
    return !!at && (pagesEl.contains(at) || tools.contains(at));
  }
  const stopTaps = listenForShiftTaps(() => {
    if (pointer || !canSave() || !inFront()) return;
    if (!active) start.click();
    else if (strokes.length) finish();
    else leave();
  });

  function editFeedback() {
    if (!active || pointer) return;
    if (!strokes.length && !comment) { toast("Draw something first, then add feedback."); return; }
    openDialog((close) => {
      const area = h("textarea", { class: "textarea", rows: 4, maxlength: 4000, autofocus: true,
        "aria-label": "Drawing feedback", placeholder: "What would you like to say about this drawing?", value: comment });
      const apply = () => {
        comment = area.value.trim();
        feedback.textContent = comment ? "Edit feedback…" : "Feedback…";
        close();
      };
      area.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); apply(); }
      });
      return h("div", { class: "dialog-body drawing-feedback" },
        h("h2", { text: "Feedback on this drawing" }), area,
        h("p", { class: "small muted", text: "Your feedback will be saved with the drawing when you click Save." }),
        h("div", { class: "dialog-actions" },
          comment ? button("Remove feedback", () => { area.value = ""; apply(); }, "danger") : null,
          button("Cancel", () => close()),
          button(comment ? "Update feedback" : "Add feedback", apply, "primary")));
    });
  }

  function finish() {
    if (!active || pointer || !strokes.length) return;
    const drawings = drawingsByPage(strokes);
    if (!drawings.length) return;
    try {
      onSave(drawings, comment);
    } catch (error) {
      toast(error?.message || "Could not save this drawing. Try again.", "error");
      return;
    }
    leave();
  }

  function leave() {
    active = false;
    pointer = null;
    strokes = [];
    comment = "";
    history.length = 0;
    for (const layer of layers.values()) layer.remove();
    layers.clear();
    pagesEl.classList.remove("drawing", "erasing", "panning");
    tools.hidden = true;
    header.hidden = false;
    start.focus();
  }

  start.addEventListener("click", () => {
    if (active || !canSave()) return;
    closeMenu();
    onStart?.();
    document.getSelection()?.removeAllRanges();
    active = true;
    header.hidden = true;
    tools.hidden = false;
    feedback.textContent = "Feedback…";
    pagesEl.classList.add("drawing");
    select(INK_COLORS.Blue);
    buttons();
    pens[0].focus();
  });

  return {
    get active() { return active; },
    dispose() {
      leave();
      tools.remove();
      pagesEl.removeEventListener("pointerdown", onDown);
      pagesEl.removeEventListener("pointermove", move);
      pagesEl.removeEventListener("pointerup", onUp);
      pagesEl.removeEventListener("pointercancel", onUp);
      pagesEl.removeEventListener("lostpointercapture", onLost);
      pagesEl.removeEventListener("contextmenu", onMenu);
      document.removeEventListener("keydown", onKey);
      stopTaps();
    },
  };
}

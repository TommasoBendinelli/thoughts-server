// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Ink belongs to the parent, never the live page. Page coordinates are CSS pixels.
// Saved drawings use the desktop's document-feedback.md §10.1 format.
// A Shift tap (shift-tap.js; in the page, told by its bridge) is Draw, and the next one Save (or, with
// nothing drawn, the end of drawing). Only where drawings are kept, never a PNG download.
import { describeError, getBlob, request } from "./api.js";
import { closeMenu, h, openDialog, toast, uuid4 } from "./dom.js";
import { INK_COLORS as colors } from "./ink.js";
import { listenForShiftTaps } from "./shift-tap.js";
const button = (label, click, style = "ghost") =>
  h("button", { class: "btn small " + style, type: "button", on: { click } }, label);

function paint(ctx, strokes, width = 1, height = 1) {
  ctx.lineWidth = 2.5;
  ctx.lineCap = ctx.lineJoin = "round";
  for (const { points, color } of strokes) {
    ctx.strokeStyle = /^#[a-f0-9]{6}$/i.test(color) ? color : colors.Blue;
    ctx.beginPath();
    ctx.moveTo(points[0][0] * width, points[0][1] * height);
    for (const [x, y] of points) ctx.lineTo(x * width, y * height);
    ctx.stroke();
  }
}

// Distance to segments as well as samples, so a quick line is erasable in the middle.
function touches(points, x, y) {
  return points.some(([u, v], i) => {
    const [a, b] = points[i - 1] || points[i];
    const dx = u - a, dy = v - b;
    const t = Math.max(0, Math.min(1, ((x - a) * dx + (y - b) * dy) / (dx * dx + dy * dy || 1)));
    return Math.hypot(x - a - t * dx, y - b - t * dy) <= 10;
  });
}

function drawingBand(strokes, page) {
  let top = page.height, bottom = 0;
  for (const { points } of strokes) for (const [, y] of points) {
    top = Math.min(top, y);
    bottom = Math.max(bottom, y);
  }
  top = Math.max(0, Math.floor(top - 160));
  const height = Math.min(page.height, Math.ceil(bottom + 160)) - top;
  const width = page.width;
  // Bound both memory and canvas dimensions, including on very long pages.
  const scale = Math.min(2, 8192 / width, 8192 / height, Math.sqrt(6000000 / (width * height)));
  if (scale < 0.2 || height <= 0) throw new Error("Draw in a smaller area of this page.");
  const round = value => Math.round(value * 100000) / 100000;
  const normalized = strokes.map(({ points, color }) => ({
    color, points: points.map(([x, y]) => [round(x / width), round((y - top) / height)]),
  }));
  if (normalized.some(s => s.points.some(([x, y]) => x < 0 || x > 1 || y < 0 || y > 1))) {
    throw new Error("The page has resized. Restore its size before saving.");
  }
  return { top, width, height, scale, normalized };
}

async function upload(canvas) {
  const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
  if (!blob) throw new Error("Could not make the page image.");
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  const sha = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, "0")).join("");
  await request("/v1/objects", { method: "POST", body: blob,
    headers: { "Content-Type": "image/png", "X-Content-SHA256": sha } });
  return { object_sha256: sha, media_type: "image/png", width: canvas.width, height: canvas.height };
}

export function attachDrawing({ frame, header, start, canSave, onStart, onSave }) {
  const layer = h("canvas", { class: "live-ink", hidden: true, "aria-label": "Draw on the page" });
  const stage = h("div", { class: "live-stage" });
  frame.replaceWith(stage);
  stage.append(frame, layer);
  let page = null, active = false, saving = false, pending = null;
  let strokes = [], pointer = null, tool = colors.Blue;
  let comment = "";
  const history = [];
  const post = message => frame.contentWindow?.postMessage({ thoughtsLivePage: 1, ...message }, "*");
  const pens = Object.entries(colors).map(([name, color]) =>
    h("button", { type: "button", class: "ink-color", title: name, "aria-label": name,
      style: { backgroundColor: color }, on: { click: () => select(color) } }));
  const erase = button("Eraser", () => select("erase"));
  const pan = button("Pan", () => select("pan"));
  const undo = button("Undo", undoLast);
  const clear = button("Clear", () => { remember(); strokes = []; redraw(); });
  const feedback = button("Feedback…", editFeedback);
  feedback.title = "Add feedback to this drawing, or right-click the canvas";
  const cancel = button("Cancel", () => leave());
  const save = button("Save", finish, "primary");
  const tools = h("div", { class: "html-page-bar ink-tools", role: "toolbar", "aria-label": "Drawing tools", hidden: true },
    pens, erase, pan, undo, clear, feedback, h("span", { class: "grow" }), cancel, save);
  header.after(tools);

  function editFeedback() {
    if (!active || saving || pointer || !canSave()) return;
    if (!strokes.length && !comment) { toast("Draw something first, then add feedback."); return; }
    openDialog(close => {
      const area = h("textarea", { class: "textarea", rows: 4, maxlength: 4000, autofocus: true,
        "aria-label": "Drawing feedback", placeholder: "What would you like to say about this drawing?", value: comment });
      const apply = () => {
        comment = area.value.trim();
        feedback.textContent = comment ? "Edit feedback…" : "Feedback…";
        close();
      };
      area.addEventListener("keydown", event => {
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
  layer.addEventListener("contextmenu", event => {
    if (!active || !canSave()) return;
    event.preventDefault();
    editFeedback();
  });

  function select(value) {
    tool = value;
    pens.forEach((pen, i) => pen.setAttribute("aria-pressed", String(Object.values(colors)[i] === tool)));
    erase.setAttribute("aria-pressed", String(tool === "erase"));
    pan.setAttribute("aria-pressed", String(tool === "pan"));
    layer.style.cursor = tool === "pan" ? "grab" : tool === "erase" ? "cell" : "crosshair";
  }
  function redraw() {
    if (!active) return;
    const dpr = Math.min(devicePixelRatio || 1, 2);
    const w = Math.round(stage.clientWidth * dpr), h = Math.round(stage.clientHeight * dpr);
    if (layer.width !== w || layer.height !== h) { layer.width = w; layer.height = h; }
    const ctx = layer.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, stage.clientWidth, stage.clientHeight);
    ctx.translate(-page.x, -page.y);
    paint(ctx, strokes);
    undo.disabled = saving || !history.length;
    save.disabled = clear.disabled = saving || !strokes.length;
    feedback.disabled = saving || (!strokes.length && !comment);
  }
  function remember() {
    history.push(strokes.slice());
    if (history.length > 100) history.shift();
  }
  function undoLast() {
    if (!saving && !pointer && history.length) { strokes = history.pop(); redraw(); }
  }
  function move(e) {
    if (e.pointerId !== pointer?.id) return;
    const box = layer.getBoundingClientRect();
    const x = Math.min(page.width, Math.max(0, page.x + e.clientX - box.left));
    const y = Math.min(page.height, Math.max(0, page.y + e.clientY - box.top));
    if (pointer.tool === "pan") {
      post({ type: "scroll", dx: pointer.x - e.clientX, dy: pointer.y - e.clientY });
      pointer.x = e.clientX;
      pointer.y = e.clientY;
    } else if (pointer.tool === "erase") {
      const kept = strokes.filter(s => !touches(s.points, x, y));
      if (kept.length === strokes.length) return;
      if (!pointer.changed) remember();
      pointer.changed = true;
      strokes = kept;
    } else {
      const points = pointer.stroke.points;
      const last = points.at(-1);
      if (last && Math.hypot(x - last[0], y - last[1]) < 0.75) return;
      if (points.length >= 5000) {
        pointer.stroke.points = points.filter((_, i) => i % 2 === 0);
      }
      pointer.stroke.points.push([x, y]);
    }
    redraw();
  }
  layer.addEventListener("pointerdown", e => {
    if (saving || pointer || e.button !== 0 || !active) return;
    // macOS Control-click can deliver a primary pointerdown before contextmenu.
    if (e.pointerType === "mouse" && e.ctrlKey) return;
    const next = { id: e.pointerId, tool, x: e.clientX, y: e.clientY };
    if (tool !== "pan" && tool !== "erase") {
      if (strokes.length >= 200) { toast("Save this drawing before adding more strokes."); return; }
      remember();
      next.stroke = { points: [], color: tool };
      strokes.push(next.stroke);
    }
    pointer = next;
    layer.setPointerCapture(e.pointerId);
    move(e);
  });
  layer.addEventListener("pointermove", move);
  layer.addEventListener("pointerup", move);
  layer.addEventListener("lostpointercapture", e => { if (e.pointerId === pointer?.id) pointer = null; });
  layer.addEventListener("wheel", e => {
    if (e.ctrlKey || saving) return;
    e.preventDefault();
    const factor = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? stage.clientHeight : 1;
    post({ type: "scroll", dx: e.deltaX * factor, dy: e.deltaY * factor });
  }, { passive: false });

  function message(data) {
    if (data.type === "position" && [data.x, data.y, data.width, data.height].every(Number.isFinite)
      && data.width > 0 && data.height > 0 && data.width <= 1e7 && data.height <= 1e7) {
      page = { x: data.x, y: data.y, width: data.width, height: data.height };
      start.disabled = false;
      redraw();
    }
    if (data.type === "snapshot" && pending && pending.id === data.id) pending.receive(data.pixels);
    if (data.type === "shiftTap") shiftTap();
  }
  function shiftTap() {
    if (saving || pointer || !canSave() || !stage.isConnected || document.querySelector("dialog[open]")) return;
    if (!active) start.click();
    else if (strokes.length) finish();
    else leave();
  }
  const stopTaps = listenForShiftTaps(shiftTap);

  // The page is untrusted. Accept only raw pixels of the expected size, on an
  // outstanding user request. Encode the PNG and build the record here.
  async function finish() {
    if (!active || !strokes.length || saving || pointer) return;
    saving = true;
    tools.inert = true;
    save.textContent = "Saving…";
    try {
      const size = [page.width, page.height];
      const { top, width, height, scale, normalized } = drawingBand(strokes, page);
      const id = uuid4();
      const pixels = await new Promise(resolve => {
        const timer = setTimeout(() => resolve(null), 12000);
        pending = { id, receive(value) { clearTimeout(timer); resolve(value); } };
        post({ type: "snapshot", id, top, width, height, scale });
      });
      pending = null;
      const canvas = h("canvas", { width: Math.round(width * scale), height: Math.round(height * scale) });
      if (!(pixels instanceof Uint8ClampedArray) || pixels.length !== canvas.width * canvas.height * 4) {
        throw new Error("Could not capture this page. Your drawing is still here.");
      }
      const ctx = canvas.getContext("2d");
      ctx.putImageData(new ImageData(pixels, canvas.width, canvas.height), 0, 0);
      if (canSave()) {
        const snapshot = await upload(canvas);
        onSave({ strokes: normalized, snapshot: { ...snapshot, page_rect: [0, top, width, height], page_size: size } }, comment);
      } else {
        ctx.scale(scale, scale);
        ctx.translate(0, -top);
        paint(ctx, strokes);
        h("a", { download: "Thoughts-drawing.png", href: canvas.toDataURL() }).click();
      }
      leave(true);
    } catch (error) {
      toast(describeError(error) || "Could not save this drawing. Try again.", "error");
    } finally {
      saving = false;
      tools.inert = false;
      save.textContent = canSave() ? "Save" : "Download";
      redraw();
    }
  }
  function leave(force = false) {
    if (saving && !force) return;
    active = false;
    pointer = null;
    strokes = [];
    comment = "";
    history.length = 0;
    tools.hidden = layer.hidden = true;
    header.hidden = false;
    start.focus();
  }
  start.disabled = true;
  start.addEventListener("click", () => {
    if (!page || active) return;
    closeMenu();
    onStart();
    active = true;
    header.hidden = true;
    tools.hidden = layer.hidden = false;
    save.textContent = canSave() ? "Save" : "Download";
    feedback.hidden = !canSave();
    feedback.textContent = "Feedback…";
    if (!canSave()) toast("Feedback is unavailable for this page. You can download a PNG.");
    select(colors.Blue);
    redraw();
    post({ type: "position" });
    pens[0].focus();
  });
  const observer = new ResizeObserver(redraw);
  observer.observe(stage);
  return {
    message, get active() { return active; },
    key(event) {
      if (event.key === "Escape") { event.preventDefault(); leave(); }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z") { event.preventDefault(); undoLast(); }
    },
    dispose() { observer.disconnect(); stopTaps(); },
  };
}

export async function showDrawing(record) {
  closeMenu();
  const { snapshot, strokes } = record.drawing;
  if (!/^[a-f0-9]{64}$/.test(snapshot?.object_sha256)) return;
  let url;
  try {
    url = URL.createObjectURL(await getBlob("/v1/objects/" + snapshot.object_sha256));
    const image = h("img", { src: url, alt: "Page when the drawing was made" });
    await image.decode();
    const canvas = h("canvas", { width: image.naturalWidth, height: image.naturalHeight });
    const ctx = canvas.getContext("2d");
    ctx.drawImage(image, 0, 0);
    const width = snapshot.page_rect?.[2] || canvas.width;
    ctx.scale(canvas.width / width, canvas.width / width);
    paint(ctx, strokes, width, canvas.height * width / canvas.width);
    await openDialog(close => {
      const body = h("div", { class: "ink-preview" },
        h("div", { class: "html-page-bar" }, h("strong", { class: "grow" }, "Drawing"), button("Close", () => close())),
        record.comment ? h("p", { class: "pre ink-comment", text: record.comment }) : null, canvas);
      return body;
    });
  } catch { toast("The drawing could not be opened.", "error"); }
  finally { if (url) URL.revokeObjectURL(url); }
}

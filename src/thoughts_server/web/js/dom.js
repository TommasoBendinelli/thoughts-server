// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Small DOM helpers: element builder, toasts, dialogs, menus and time formatting.
// No inline event handlers anywhere (the page's CSP forbids them): listeners are attached here.

/**
 * h("button", {class: "btn", on: {click}}, "Text") builds an element.
 * Attributes: class, text, html is not supported (never build markup from data),
 * dataset {}, style {} or string, on {event: fn}, any other key as an attribute
 * (false/null/undefined leave it out, true sets it empty).
 */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (key === "on") for (const [event, fn] of Object.entries(value)) el.addEventListener(event, fn);
    else if (key === "value" && "value" in el) el.value = value;
    else if (key === "checked" || key === "disabled" || key === "selected") el[key] = Boolean(value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(el, child);
    else el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

/** Replaces an element's children; null, undefined and false children are left out. */
export function fill(el, ...children) {
  clear(el);
  append(el, children);
  return el;
}

export function clear(el) {
  while (el.firstChild) el.firstChild.remove();
  return el;
}

export function spinner(label) {
  return h("span", { class: "row muted" }, h("span", { class: "spinner", "aria-hidden": "true" }), label || "");
}

export function stateView({ title, text, error = false, loading = false, action = null }) {
  return h("div", { class: "state" + (error ? " error" : ""), role: error ? "alert" : "status" },
    loading ? h("span", { class: "spinner", "aria-hidden": "true" }) : null,
    title ? h("h2", { text: title }) : null,
    text ? h("p", { text }) : null,
    action ? h("div", { class: "actions" }, action) : null);
}

export function toast(message, kind = "", duration = kind === "error" ? 6000 : 3500) {
  const host = document.getElementById("toasts");
  if (!host) return;
  const el = h("div", { class: "toast" + (kind ? " " + kind : "") }, message);
  host.append(el);
  setTimeout(() => el.remove(), duration);
  return el;
}

/** A modal <dialog>; resolves with the value given to close(value), or null when dismissed. */
export function openDialog(build) {
  return new Promise((resolve) => {
    const dialog = h("dialog", { class: "dialog" });
    let result = null;
    const close = (value = null) => { result = value; dialog.close(); };
    dialog.append(build(close));
    dialog.addEventListener("close", () => { dialog.remove(); resolve(result); });
    dialog.addEventListener("click", (event) => { if (event.target === dialog) close(null); });
    document.body.append(dialog);
    dialog.showModal();
    const focus = dialog.querySelector("[autofocus], input, textarea, button.primary");
    focus?.focus();
  });
}

let openMenuEl = null;
/** A popup menu anchored under `anchor`; items: [{label, onSelect, danger}] or DOM nodes. */
export function openMenu(anchor, content) {
  closeMenu();
  const menu = h("div", { class: "menu", role: "menu" }, content);
  document.body.append(menu);
  const rect = anchor.getBoundingClientRect();
  const width = menu.offsetWidth;
  const left = Math.max(16, Math.min(window.innerWidth - width - 16, rect.right - width));
  menu.style.left = left + "px";
  menu.style.top = (rect.bottom + 6) + "px";
  openMenuEl = menu;
  const onDown = (event) => {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) closeMenu();
  };
  const onKey = (event) => { if (event.key === "Escape") closeMenu(); };
  setTimeout(() => {
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
  });
  menu._cleanup = () => {
    document.removeEventListener("pointerdown", onDown);
    document.removeEventListener("keydown", onKey);
  };
  return menu;
}

export function closeMenu() {
  if (openMenuEl) {
    openMenuEl._cleanup?.();
    openMenuEl.remove();
    openMenuEl = null;
  }
}

// ---------- Time ----------

export function parseTime(value) {
  if (typeof value !== "string" || !value) return null;
  // ISO 8601 with a zone; Kotlin's Instant.toString may carry up to 9 fraction digits.
  const trimmed = value.replace(/(\.\d{3})\d+/, "$1");
  const time = Date.parse(trimmed);
  if (Number.isNaN(time)) return null;
  if (!/(Z|[+-]\d\d:?\d\d)$/i.test(trimmed)) return null;
  return time;
}

const dayFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
const dayYearFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const fullFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

export function formatFull(ms) {
  return ms == null ? "" : fullFormat.format(new Date(ms));
}

/** "14:05", "Yesterday 14:05", "12 Nov", "12 Nov 2025". */
export function formatWhen(ms, now = Date.now()) {
  if (ms == null) return "";
  const date = new Date(ms);
  const today = new Date(now);
  const startOfToday = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  if (ms >= startOfToday) return timeFormat.format(date);
  if (ms >= startOfToday - 86400000) return "Yesterday " + timeFormat.format(date);
  if (date.getFullYear() === today.getFullYear()) return dayFormat.format(date);
  return dayYearFormat.format(date);
}

/** "in 3 days", "2 hours ago", "now". */
export function formatRelative(ms, now = Date.now()) {
  if (ms == null) return "";
  const diff = ms - now;
  const abs = Math.abs(diff);
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const units = [["year", 365 * 86400000], ["month", 30 * 86400000], ["week", 7 * 86400000],
    ["day", 86400000], ["hour", 3600000], ["minute", 60000]];
  for (const [unit, size] of units) {
    if (abs >= size) return rtf.format(Math.round(diff / size), unit);
  }
  return "now";
}

export function formatDay(ms) {
  if (ms == null) return "";
  const date = new Date(ms);
  return (date.getFullYear() === new Date().getFullYear() ? dayFormat : dayYearFormat).format(date);
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " KB";
  return (bytes / 1024 / 1024).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0) + " MB";
}

export function uuid4() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/** localStorage that never throws (private windows, blocked storage). */
export const store = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); return true; } catch { return false; } },
  remove(key) { try { localStorage.removeItem(key); } catch { /* ignore */ } },
  getJson(key, fallback) {
    const raw = this.get(key);
    if (raw == null) return fallback;
    try { return JSON.parse(raw); } catch { return fallback; }
  },
  setJson(key, value) { return this.set(key, JSON.stringify(value)); },
};

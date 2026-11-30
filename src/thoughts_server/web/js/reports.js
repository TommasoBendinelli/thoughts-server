// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Problem reports (protocol/problem-reports.md): "Report a problem…" for everyone, and for the person
// who runs the server the list of reports (#/reports) and one report with its picture and logs
// (#/reports/<id>).

import { capabilities, describeError, getBlob, getJson, postJson, request } from "./api.js";
import { fill, formatFull, formatWhen, h, openDialog, parseTime, stateView, toast } from "./dom.js";

const LOG_PREVIEW_BYTES = 256 * 1024;
const MAX_PICTURE_BYTES = 12 * 1024 * 1024;

// ---------- This page's own recent errors, sent with a report ----------

const recent = [];
const MAX_RECENT = 200;

function remember(kind, parts) {
  const text = parts.map((part) => {
    if (part instanceof Error) return `${part.name}: ${part.message}\n${part.stack || ""}`;
    if (typeof part === "string") return part;
    try { return JSON.stringify(part); } catch { return String(part); }
  }).join(" ").slice(0, 2000);
  recent.push(`${new Date().toISOString()} ${kind} ${text}`);
  if (recent.length > MAX_RECENT) recent.splice(0, recent.length - MAX_RECENT);
}

/** Keeps the page's console errors and warnings and uncaught errors (never request bodies or tokens). */
export function installErrorLog() {
  for (const kind of ["error", "warn"]) {
    const original = console[kind].bind(console);
    console[kind] = (...parts) => { remember(kind, parts); original(...parts); };
  }
  window.addEventListener("error", (event) => remember("uncaught", [event.error || event.message]));
  window.addEventListener("unhandledrejection", (event) => remember("unhandled", [event.reason]));
}

// ---------- Who may read ----------

let access = null;
/** {can_send, can_read}, or null when this server takes no reports. */
export async function reportAccess() {
  if (access) return access;
  if (!(await capabilities()).has("problem_reports_v1")) return null;
  access = await getJson("/v1/problem-reports/access").catch(() => null);
  return access;
}
export function forgetAccess() { access = null; }

export async function newReportCount() {
  if (!(await reportAccess())?.can_read) return 0;
  const listed = await getJson("/v1/problem-reports?status=new&limit=1").catch(() => null);
  return listed?.counts?.new || 0;
}

// ---------- Sending (from the web app) ----------

async function fileToBase64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

export function reportProblemDialog() {
  return openDialog((close) => {
    const kind = h("select", { class: "input", "aria-label": "Kind" },
      h("option", { value: "problem", text: "Something does not work" }),
      h("option", { value: "idea", text: "An idea or a wish" }));
    const text = h("textarea", { class: "textarea", rows: "6", autofocus: true,
      placeholder: "What happened, and what did you expect? The more exact, the easier to fix." });
    const picture = h("input", { type: "file", accept: "image/png,image/jpeg" });
    const errors = h("input", { type: "checkbox", checked: true, id: "report-errors" });
    const status = h("div", { class: "small muted", role: "status" });
    const send = h("button", { class: "btn primary", type: "button" }, "Send");
    send.addEventListener("click", async () => {
      const description = text.value.trim();
      if (!description) { status.textContent = "Say in a few words what happened."; text.focus(); return; }
      const file = picture.files?.[0] || null;
      if (file && file.size > MAX_PICTURE_BYTES) { status.textContent = "The picture is larger than 12 MB."; return; }
      send.disabled = true;
      status.textContent = "Sending…";
      try {
        const body = {
          kind: kind.value, description, client_time: new Date().toISOString(),
          context: `Thoughts Web ${location.hash || "#/notes"}`,
          app: { name: "thoughts-web", version: "", platform: "web", os: navigator.userAgent.slice(0, 128) },
          screenshot: file ? { data: await fileToBase64(file) } : null,
          logs: errors.checked && recent.length ? [{ name: "web-console", text: recent.join("\n") + "\n" }] : [],
        };
        await postJson("/v1/problem-reports", body);
        close(true);
        toast("Thanks — your report was sent.", "ok");
      } catch (error) {
        send.disabled = false;
        status.textContent = describeError(error);
      }
    });
    return h("div", { class: "dialog-body report-dialog" },
      h("h2", { text: "Report a problem" }),
      h("p", { class: "small muted", text: "Your report goes to the person who runs this Thoughts server." }),
      kind, text,
      h("div", { class: "field" }, h("label", { text: "A picture (optional)" }), picture),
      h("label", { class: "row small", for: "report-errors" }, errors,
        h("span", { text: `Include this page's recent errors (${recent.length})` })),
      status,
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(false) } }, "Cancel"),
        send));
  });
}

// ---------- Reading ----------

const senderOf = (report) => {
  const who = report.username || report.sender?.username || report.device_name || report.sender?.device_name || "Unknown";
  const library = report.library_id || report.sender?.library_id;
  return library && library !== "default" ? `${who} · Library ${library}` : who;
};
const APP_NAMES = { "thoughts-desktop": "Desktop app", "thoughts-android": "Phone app", "thoughts-web": "Thoughts Web" };
const PLATFORMS = { macos: "Mac", windows: "Windows", linux: "Linux", android: "Android", web: "" };
const appOf = (app = {}) => [[APP_NAMES[app.name] || app.name, app.version].filter(Boolean).join(" "),
  PLATFORMS[app.platform] ?? app.platform].filter(Boolean).join(" · ");
const kindChip = (kind) => h("span", { class: kind === "idea" ? "chip accent" : "chip warn", text: kind === "idea" ? "Idea" : "Problem" });

export function mount(main, { reportId = null, query = new URLSearchParams() } = {}) {
  let alive = true;
  const page = h("div", { class: "page reports" });
  main.append(page);
  const show = (...children) => { if (alive) fill(page, ...children); };
  show(stateView({ loading: true, text: "Loading problem reports…" }));
  (reportId ? showReport(reportId, show) : showList(query.get("status") || "new", show)).catch((error) => {
    show(stateView({ title: "Cannot show problem reports", text: describeError(error), error: true }));
  });
  return () => { alive = false; };
}

async function showList(status, show) {
  if (!(await reportAccess())?.can_read) {
    show(stateView({ title: "Problem reports", text: "Only the person who runs this server reads problem reports." }));
    return;
  }
  const listed = await getJson(`/v1/problem-reports?status=${encodeURIComponent(status)}&limit=200`);
  const seg = (value, label) => h("a", { class: "btn small" + (value === status ? " primary" : ""),
    href: `#/reports?status=${value}` }, label);
  const counts = listed.counts || {};
  const rows = listed.reports.map((report) => h("li", {},
    h("a", { class: "list-item", href: `#/reports/${encodeURIComponent(report.report_id)}` },
      h("div", { class: "grow" },
        h("div", { class: "title ellipsis", text: report.summary || "(no description)" }),
        h("div", { class: "meta row wrap small muted" },
          kindChip(report.kind),
          h("span", { text: formatWhen(parseTime(report.received_at)) }),
          h("span", { class: "faint", text: "·" }),
          h("span", { text: senderOf(report) }),
          appOf(report.app) ? h("span", { class: "faint", text: "·" }) : null,
          appOf(report.app) ? h("span", { text: appOf(report.app) }) : null,
          report.has_screenshot ? h("span", { class: "chip", text: "Picture" }) : null,
          report.logs ? h("span", { class: "chip", text: `${report.logs} log${report.logs === 1 ? "" : "s"}` }) : null,
          report.status === "handled" ? h("span", { class: "chip ok", text: "Handled" }) : null)))));
  show(
    h("div", { class: "page-head" }, h("h1", { text: "Problem reports" }),
      h("div", { class: "row" }, seg("new", `New (${counts.new || 0})`), seg("handled", `Handled (${counts.handled || 0})`), seg("all", "All"))),
    rows.length ? h("ul", { class: "list card" }, rows)
      : stateView({ title: status === "new" ? "No new reports" : "No reports", text: "Reports people send from the apps appear here." }));
}

async function showReport(reportId, show) {
  const path = `/v1/problem-reports/${encodeURIComponent(reportId)}`;
  const report = await getJson(path);
  const meta = [
    ["Sent by", report.sender?.username ? senderOf(report) : null],
    ["Device", report.sender?.device_name + (report.sender?.username || report.sender?.library_id === "default" ? "" : ` · Library ${report.sender?.library_id}`)],
    ["App", appOf(report.app)],
    ["System", report.app?.os],
    ["Where", report.context],
    ["Received", formatFull(parseTime(report.received_at))],
    ["Device clock", report.client_time],
    ["Secrets removed", report.redactions ? String(report.redactions) : null],
  ].filter(([, value]) => value);
  const statusButton = h("button", { class: "btn", type: "button" }, report.status === "handled" ? "Mark as New" : "Mark as Handled");
  statusButton.addEventListener("click", async () => {
    statusButton.disabled = true;
    try {
      const next = report.status === "handled" ? "new" : "handled";
      await postJson(`${path}/status`, { status: next });
      report.status = next;
      toast(next === "handled" ? "Marked as handled" : "Marked as new");
      location.hash = "#/reports";
    } catch (error) {
      statusButton.disabled = false;
      toast(describeError(error), "error");
    }
  });
  const picture = report.screenshot ? h("div", { class: "report-picture" }, h("span", { class: "spinner" })) : null;
  if (picture) {
    getBlob(`${path}/screenshot`, { cache: "no-store" }).then((blob) => {
      const url = URL.createObjectURL(blob);
      const img = h("img", { alt: "The app's window when the report was sent", src: url });
      img.addEventListener("click", () => openPicture(url));
      fill(picture, img);
    }, (error) => fill(picture, h("div", { class: "notice error", text: describeError(error) })));
  }
  show(
    h("div", { class: "page-head" },
      h("a", { class: "btn small ghost", href: "#/reports" }, "← Problem reports"),
      h("h1", { class: "grow" }, kindChip(report.kind), " ", report.description.split("\n")[0].slice(0, 120)),
      statusButton),
    h("div", { class: "card report-body" },
      h("div", { class: "pre", text: report.description }),
      h("dl", { class: "report-meta small" }, meta.flatMap(([label, value]) => [h("dt", { text: label }), h("dd", { text: value })]))),
    picture,
    report.logs.length ? h("div", { class: "section" }, h("h2", { text: "Logs" }), report.logs.map((log) => logView(path, log))) : null);
}

function openPicture(url) {
  const box = h("div", { class: "lightbox", role: "dialog", "aria-label": "Picture", tabindex: "-1" }, h("img", { alt: "", src: url }));
  const close = () => { box.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (event) => { if (event.key === "Escape") close(); };
  box.addEventListener("click", close);
  document.addEventListener("keydown", onKey);
  document.body.append(box);
  box.focus();
}

function logView(path, log) {
  const body = h("pre", { class: "report-log mono", hidden: true });
  const toggle = h("button", { class: "btn small", type: "button" }, "Show");
  const download = h("button", { class: "btn small ghost", type: "button" }, "Download");
  let text = null;
  const load = async () => {
    if (text === null) text = await (await request(`${path}/logs/${log.index}`)).text();
    return text;
  };
  toggle.addEventListener("click", async () => {
    if (!body.hidden) { body.hidden = true; toggle.textContent = "Show"; return; }
    toggle.disabled = true;
    try {
      const all = await load();
      body.textContent = all.length > LOG_PREVIEW_BYTES ? `… (the first ${all.length - LOG_PREVIEW_BYTES} characters are left out here; Download has them)\n` + all.slice(-LOG_PREVIEW_BYTES) : all;
      body.hidden = false;
      toggle.textContent = "Hide";
    } catch (error) {
      toast(describeError(error), "error");
    } finally {
      toggle.disabled = false;
    }
  });
  download.addEventListener("click", async () => {
    try {
      const url = URL.createObjectURL(new Blob([await load()], { type: "text/plain" }));
      const link = h("a", { href: url, download: `${log.name || "log"}.txt` });
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (error) {
      toast(describeError(error), "error");
    }
  });
  return h("div", { class: "card report-log-card" },
    h("div", { class: "row" }, h("span", { class: "grow mono ellipsis", text: log.name }),
      h("span", { class: "small muted", text: `${Math.max(1, Math.round(log.bytes / 1024))} KB` }), toggle, download),
    body);
}

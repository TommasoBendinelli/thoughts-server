// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Thoughts Web: the shell (top bar with Notes · Library · Review and the account menu), hash
// routing (#/notes, #/library, #/review …, so the server needs no fallback route) and sign-in state.

import * as agent from "./agent.js";
import { KEYS, describeError, getJson, onUnauthorized, session } from "./api.js";
import { changePasswordDialog, checkSession, logout, renderLogin } from "./auth.js";
import { clear, closeMenu, h, openDialog, openMenu, stateView, store, toast } from "./dom.js";
import { libraryData } from "./library-data.js";
import * as library from "./library.js";
import { openPendingAddress, takeAddressFromLink, unmountLiveView } from "./live-view.js";
import * as notes from "./notes.js";
import * as reports from "./reports.js";
import { outbox } from "./outbox.js";
import * as review from "./review.js";
import { forgetPdfs } from "./viewer.js";

const root = document.getElementById("app");
takeAddressFromLink();
reports.installErrorLog();
let mounted = null; // the current view's unmount
let canReadReports = false;
let hasServerAgent = false;
// The server's admin page (admin.html, protocol/server-admin.md): offered to the server's own Library.
let hasServerAdmin = false;
let shell = null;
let signedIn = false;
const cleanups = [];

// ---------- Theme ----------

function applyTheme(choice) {
  if (choice === "light" || choice === "dark") document.documentElement.dataset.theme = choice;
  else delete document.documentElement.dataset.theme;
}
applyTheme(store.get(KEYS.theme));

// ---------- Routing ----------

function parseRoute() {
  const raw = location.hash.replace(/^#/, "") || "/notes";
  const [path, search = ""] = raw.split("?");
  const parts = path.split("/").filter(Boolean).map((p) => decodeURIComponent(p));
  return { parts, query: new URLSearchParams(search) };
}

function render() {
  if (!signedIn) return;
  unmountLiveView();
  closeMenu();
  const { parts, query } = parseRoute();
  // #/reports and #/agent are reached from the account menu, not a tab.
  const tab = ["notes", "library", "review", "reports", "agent"].includes(parts[0]) ? parts[0] : "notes";
  if (tab !== parts[0]) { location.replace("#/notes"); return; }
  for (const link of shell.tabs.querySelectorAll(".tab")) {
    link.setAttribute("aria-current", link.dataset.tab === tab ? "page" : "false");
  }
  mounted?.();
  mounted = null;
  window.scrollTo({ top: 0 });
  const main = shell.main;
  clear(main);
  try {
    if (tab === "notes") mounted = notes.mount(main, { noteId: parts[1] || null });
    else if (tab === "reports") mounted = reports.mount(main, { reportId: parts[1] || null, query });
    else if (tab === "agent") mounted = agent.mount(main);
    else if (tab === "library") mounted = library.mount(main, { view: parts[1] === "doc" ? "doc" : "list", query });
    else mounted = review.mount(main, { view: parts[1] === "session" ? "session" : "overview", query });
  } catch (error) {
    console.error(error);
    main.replaceChildren(stateView({ title: "Something went wrong", text: describeError(error), error: true }));
  }
  openPendingAddress().catch((error) => console.warn(error));
}

window.addEventListener("hashchange", render);

// ---------- Shell ----------

function initials() {
  const name = session.username || session.deviceId || "?";
  return name.trim().slice(0, 1).toUpperCase() || "?";
}

function buildShell() {
  const count = (tab) => h("span", { class: "count", hidden: true, dataset: { count: tab } });
  const tab = (id, label) => h("a", { class: "tab", href: `#/${id}`, dataset: { tab: id } }, label, count(id));
  const tabs = h("nav", { class: "tabs", "aria-label": "Sections" }, tab("notes", "Notes"), tab("library", "Library"), tab("review", "Review"));
  const pendingDot = h("span", { class: "pending", hidden: true, title: "Answers wait to upload" });
  const account = h("button", { class: "account-btn", type: "button", "aria-label": "Account", "aria-haspopup": "menu" }, initials(), pendingDot);
  account.addEventListener("click", () => showAccountMenu(account));
  const bar = h("header", { class: "topbar" },
    h("a", { class: "brand", href: "#/notes" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Thoughts" })),
    tabs, account);
  const main = h("main", { id: "main" });
  clear(root).append(bar, main);
  return { bar, tabs, main, account, pendingDot };
}

function setCount(tab, value) {
  const el = shell?.tabs.querySelector(`[data-count="${tab}"]`);
  if (!el) return;
  el.hidden = !value;
  el.textContent = value > 99 ? "99+" : String(value || "");
}

let newReports = 0;

function showAccountMenu(anchor) {
  const theme = store.get(KEYS.theme) || "auto";
  const seg = (value, label) => {
    const button = h("button", { type: "button", "aria-pressed": String(theme === value) }, label);
    button.addEventListener("click", () => {
      if (value === "auto") store.remove(KEYS.theme); else store.set(KEYS.theme, value);
      applyTheme(value);
      closeMenu();
    });
    return button;
  };
  const pending = outbox.describeState();
  const rejected = outbox.rejected().length;
  const item = (label, onSelect, extra = {}) => h("button", { type: "button", role: "menuitem", ...extra, on: { click: () => { closeMenu(); onSelect(); } } }, label);
  openMenu(anchor, [
    h("div", { class: "menu-head" },
      h("strong", { text: session.username || "Signed in with a device token" }),
      session.library?.name ? h("span", { class: "small muted", text: `Library: ${session.library.name}` }) : null,
      session.deviceId ? h("div", { class: "small faint mono ellipsis", title: "This browser's device", text: session.deviceId }) : null),
    pending ? h("div", { class: "notice warn", style: "margin: 6px" }, pending) : null,
    pending ? item("Upload now", () => outbox.flush().then((ok) => toast(ok ? "Uploaded" : outbox.describeState() || "Uploaded"))) : null,
    rejected ? h("div", { class: "notice error", style: "margin: 6px" }, `${rejected} answer${rejected === 1 ? " was" : "s were"} refused by the server`) : null,
    h("div", { class: "small muted", style: "padding: 6px 10px 0" }, "Appearance"),
    h("div", { class: "seg" }, seg("auto", "Auto"), seg("light", "Light"), seg("dark", "Dark")),
    hasServerAgent ? item("Server agent…", () => { location.hash = "#/agent"; }) : null,
    item("Report a problem…", () => reports.reportProblemDialog()),
    hasServerAdmin ? item("Server admin", () => { location.assign("admin.html"); }) : null,
    canReadReports ? item(newReports ? `Problem reports (${newReports} new)` : "Problem reports", () => { location.hash = "#/reports"; }) : null,
    session.web ? item("Change password", () => changePasswordDialog()) : null,
    item("Sign out", () => signOut()),
  ]);
}

// ---------- Signed in / out ----------

function enterApp() {
  signedIn = true;
  shell = buildShell();
  notes.notesStore.start();
  cleanups.push(notes.notesStore.subscribe((s) => setCount("notes", s.unreadCount)));
  const recount = () => {
    if (!libraryData.loaded) return;
    try { setCount("review", review.dueCounts().total); } catch (error) { console.warn(error); }
  };
  cleanups.push(libraryData.subscribe(recount));
  const timer = setInterval(() => {
    recount();
    // Cards and events change on other devices: read them again now and then.
    if (!document.hidden && libraryData.loaded && Date.now() - libraryData.loadedAt > 5 * 60000) libraryData.load().catch(() => {});
  }, 60000);
  cleanups.push(() => clearInterval(timer));
  const showPending = () => { shell.pendingDot.hidden = outbox.count === 0; };
  cleanups.push(outbox.subscribe(showPending));
  showPending();
  outbox.flush();
  libraryData.load().catch(() => {});
  const recountReports = () => reports.reportAccess().then(async (access) => {
    canReadReports = !!access?.can_read;
    newReports = canReadReports ? await reports.newReportCount() : 0;
  }).catch(() => {});
  recountReports();
  agent.agentAvailable().then((available) => { hasServerAgent = available; }).catch(() => {});
  // Asked with this device's token: only the server's own Library announces the admin page.
  getJson("/v1/health").then((health) => {
    hasServerAdmin = (health?.capabilities || []).includes("server_admin_v1");
  }).catch(() => {});
  const reportTimer = setInterval(() => { if (!document.hidden) recountReports(); }, 5 * 60000);
  cleanups.push(() => clearInterval(reportTimer));
  if (!location.hash) location.replace("#/notes");
  render();
}

function leaveApp() {
  signedIn = false;
  unmountLiveView();
  mounted?.();
  mounted = null;
  for (const fn of cleanups.splice(0)) fn();
  notes.notesStore.stop();
  notes.forgetImages();
  forgetPdfs();
  libraryData.reset();
  reports.forgetAccess();
  canReadReports = false;
  hasServerAgent = false;
  hasServerAdmin = false;
  newReports = 0;
  closeMenu();
  shell = null;
}

async function signOut() {
  if (outbox.count > 0 && !(await outbox.flush())) {
    const confirmed = await openDialog((close) => h("div", { class: "dialog-body" },
      h("h2", { text: "Sign out anyway?" }),
      h("p", { text: `${outbox.describeState()}. Signing out discards ${outbox.count === 1 ? "it" : "them"}: this browser cannot send ${outbox.count === 1 ? "it" : "them"} after its session ends.` }),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(false) } }, "Stay signed in"),
        h("button", { class: "btn danger", type: "button", on: { click: () => close(true) } }, "Sign out"))));
    if (!confirmed) return;
    outbox.discardAll();
  }
  leaveApp();
  await logout();
  showLogin();
}

function showLogin(message, connect) {
  renderLogin(root, () => enterApp(), { message, connect });
}

/** What the connect page of an invite link handed over ({username, invite}), once. */
function takeConnect() {
  try {
    const raw = sessionStorage.getItem(KEYS.connect);
    if (raw === null) return null;
    sessionStorage.removeItem(KEYS.connect);
    const value = JSON.parse(raw);
    return value && typeof value.username === "string" ? { username: value.username, invite: typeof value.invite === "string" ? value.invite : null } : null;
  } catch {
    return null;
  }
}

onUnauthorized(() => {
  if (!signedIn) return;
  leaveApp();
  session.clear();
  showLogin("Your session ended. Please sign in again.");
});

async function start() {
  const connect = takeConnect();
  try {
    // An invite asks for a new password even when this browser is signed in (as someone else, maybe).
    if (connect?.invite) showLogin(undefined, connect);
    else if (await checkSession()) enterApp();
    else showLogin(undefined, connect);
  } catch (error) {
    root.replaceChildren(stateView({
      title: "Cannot reach Thoughts", text: describeError(error), error: true,
      action: h("button", { class: "btn primary", on: { click: () => start() } }, "Try again"),
    }));
  }
}

start();

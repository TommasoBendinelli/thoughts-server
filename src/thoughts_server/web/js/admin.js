// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The server's admin page (protocol/server-admin.md): /app/admin.html, opened with the admin token that
// `thoughts-admin admin-token` made on the server. Every Library with its people, devices and numbers;
// #library/<id> shows one Library. The token is kept in this tab's session storage only (gone when the tab
// closes) and sent only as the bearer token of /v1/admin/ requests.

import { KEYS } from "./api.js";
import { fill, formatBytes, formatFull, formatWhen, h, openDialog, parseTime, stateView, store, toast } from "./dom.js";

const TOKEN_KEY = "thoughts.admin.token";
const USERNAME = /^[a-z0-9][a-z0-9._-]{2,31}$/;
const MIN_PASSWORD = 10;
const root = document.getElementById("app");

const theme = store.get(KEYS.theme);
if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;

function savedToken() {
  try { return sessionStorage.getItem(TOKEN_KEY); } catch { return null; }
}
function keepToken(token) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token); else sessionStorage.removeItem(TOKEN_KEY);
  } catch { /* without session storage the token lives until the page is left */ }
  memoryToken = token;
}
let memoryToken = savedToken();

class AdminError extends Error {
  constructor(status, message, retryAfter = null) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

async function call(path, { method = "GET", body, token = memoryToken } = {}) {
  const init = { method, headers: { Authorization: "Bearer " + token }, cache: "no-store", credentials: "omit",
    referrerPolicy: "no-referrer" };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch("/v1/admin/" + path, init);
  } catch {
    throw new AdminError(0, "The server does not answer. Check the connection and try again.");
  }
  if (response.status === 204) return null;
  let value = null;
  try { value = await response.json(); } catch { /* an empty or non-JSON answer */ }
  if (!response.ok) {
    const detail = typeof value?.detail === "string" ? value.detail
      : Array.isArray(value?.detail) ? value.detail.map((entry) => entry.msg || "").join("; ")
        : `The server answered ${response.status}.`;
    const retry = Number(response.headers.get("Retry-After")) || null;
    if (response.status === 401 && token === memoryToken) {
      keepToken(null);
      showUnlock("The admin token no longer works. Paste the current one.");
    }
    throw new AdminError(response.status, detail, retry);
  }
  return value;
}

const enc = encodeURIComponent;
const when = (iso) => (iso ? formatWhen(parseTime(iso)) : "never");
const plural = (n, word, many = word + "s") => `${n} ${n === 1 ? word : many}`;
// When a sign-in link stops working (a date ahead, which formatWhen does not show).
const until = (iso) => formatFull(parseTime(iso));
// Libraries hold gigabytes: formatBytes stops at MB.
const size = (bytes) => (bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(bytes < 10 * 1024 ** 3 ? 2 : 1)} GB`
  : formatBytes(bytes));

function describe(error) {
  if (error.status === 429) {
    const minutes = error.retryAfter ? Math.max(1, Math.ceil(error.retryAfter / 60)) : 15;
    return `Too many wrong admin tokens from this address. Try again in ${plural(minutes, "minute")}.`;
  }
  return error.message || String(error);
}

// ---------- Frame ----------

function bar() {
  return h("header", { class: "topbar" },
    h("a", { class: "brand", href: "#" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Server admin" })),
    h("div", { class: "grow" }),
    h("a", { class: "btn ghost small", href: "./" }, "Thoughts Web"),
    memoryToken ? h("button", { class: "btn small", type: "button", on: { click: lock } }, "Lock") : null);
}

function frame(...children) {
  fill(root, bar(), h("main", { class: "page admin" }, ...children));
}

function lock() {
  keepToken(null);
  history.replaceState(null, "", location.pathname);
  showUnlock();
}

// ---------- Unlock ----------

function showUnlock(problem = "") {
  const token = h("input", { id: "admin-token", class: "input mono", type: "password", autocomplete: "off",
    spellcheck: "false", required: true });
  const error = h("div", { class: "form-error", role: "alert", hidden: !problem, text: problem });
  const submit = h("button", { class: "btn primary block", type: "submit" }, "Unlock");
  const onSubmit = async (event) => {
    event.preventDefault();
    const value = token.value.trim();
    if (!value) return;
    submit.disabled = true;
    error.hidden = true;
    try {
      await call("libraries", { token: value });
      keepToken(value);
      route();
    } catch (failure) {
      submit.disabled = false;
      error.textContent = failure.status === 401 ? "This is not the admin token."
        : failure.status === 404 ? "This server has no admin page yet. On the server, run "
          + "thoughts-admin admin-token --env-file /etc/thoughts/server.env, then restart the API."
          : describe(failure);
      error.hidden = false;
    }
  };
  fill(root, h("div", { class: "login" }, h("div", { class: "card login-card" },
    h("div", { class: "brand" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Server admin" })),
    h("p", { class: "lead" }, "Every Library on this server, its people and devices."),
    h("form", { on: { submit: onSubmit } },
      h("div", { class: "field" }, h("label", { for: "admin-token" }, "Admin token"), token),
      h("p", { class: "small muted", text: "The token stays in this tab only. thoughts-admin admin-token makes a new one." }),
      error, submit),
    h("a", { class: "btn ghost block", href: "./" }, "Back to Thoughts Web"))));
  token.focus();
}

// ---------- Numbers ----------

function tiles(entries) {
  return h("div", { class: "admin-stats" }, entries.map(([value, label]) =>
    h("div", { class: "admin-stat" }, h("strong", { text: String(value) }), h("span", { text: label }))));
}

function numbers(stats) {
  return [
    plural(stats.projects, "Project"), plural(stats.documents, "document"), plural(stats.review_cards, "card"),
    plural(stats.notes, "note"), size(stats.stored_bytes), plural(stats.devices, "device"),
  ].join(" · ");
}

// ---------- All Libraries ----------

async function showLibraries() {
  frame(stateView({ loading: true, text: "Reading every Library…" }));
  let body;
  try {
    body = await call("libraries");
  } catch (error) {
    if (error.status !== 401) frame(stateView({ title: "Cannot read the Libraries", text: describe(error), error: true }));
    return;
  }
  const total = body.totals;
  const newPerson = h("button", { class: "btn primary", type: "button", disabled: !body.can_add_people,
    title: body.can_add_people ? null : "This server makes no Libraries for new people (THOUGHTS_ACCOUNT_LIBRARIES_FILE is not set)",
    on: { click: () => newPersonDialog() } }, "New person…");
  const rows = body.libraries.map((entry) => h("li", {},
    h("a", { class: "list-item", href: `#library/${enc(entry.library_id)}` },
      h("div", { class: "grow" },
        h("div", { class: "row wrap" },
          h("span", { class: "title", text: entry.name }),
          entry.default ? h("span", { class: "chip accent", text: "This server's own" }) : null,
          entry.error ? h("span", { class: "chip danger", text: "Not readable" }) : null),
        h("div", { class: "meta", text: entry.people.length ? entry.people.join(", ") : "No people yet" }),
        h("div", { class: "meta", text: entry.error || numbers(entry.stats) }),
        h("div", { class: "meta faint", text: `Last change ${when(entry.last_activity_at)} · ${entry.library_id}` })),
      h("span", { class: "faint", "aria-hidden": "true", text: "›" }))));
  frame(
    h("div", { class: "page-head" }, h("h1", { text: "Libraries" }), newPerson),
    tiles([[total.libraries, "Libraries"], [total.people, "people"], [total.projects, "Projects"],
      [total.documents, "documents"], [total.review_cards, "review cards"], [size(total.stored_bytes), "stored"],
      [total.devices, "devices"]]),
    h("ul", { class: "list card" }, rows));
}

// ---------- One Library ----------

let showSignedOut = false;
let showServer = false;

async function showLibrary(libraryId) {
  frame(stateView({ loading: true, text: "Reading the Library…" }));
  let entry;
  try {
    entry = await call(`libraries/${enc(libraryId)}`);
  } catch (error) {
    if (error.status !== 401) frame(stateView({ title: "Cannot read this Library", text: describe(error), error: true,
      action: h("a", { class: "btn", href: "#" }, "All Libraries") }));
    return;
  }
  const reload = () => showLibrary(libraryId);
  const stats = entry.stats;
  frame(
    h("a", { class: "btn ghost small admin-back", href: "#" }, "‹ All Libraries"),
    h("div", { class: "page-head" },
      h("div", { class: "grow" }, h("h1", { text: entry.name }),
        h("div", { class: "small muted mono", text: entry.library_id }))),
    entry.error ? h("div", { class: "notice error", text: entry.error }) : null,
    tiles([[stats.projects, "Projects"], [stats.documents, "documents"], [stats.review_cards, "review cards"],
      [stats.notes, "notes"], [size(stats.stored_bytes), "stored"], [stats.devices, "devices"],
      [stats.web_sessions, "browser sessions"], [stats.shared_projects, "shared Projects"]]),
    h("p", { class: "small muted", text: `Last change ${when(entry.last_activity_at)}.` }),
    peopleSection(entry, reload),
    devicesSection(entry, reload),
    projectsSection(entry));
}

function sectionHead(title, ...actions) {
  return h("div", { class: "admin-section-head" }, h("h2", { text: title }), ...actions);
}

function peopleSection(entry, reload) {
  const logins = entry.logins || [];
  const rows = logins.map((login) => h("li", { class: "admin-row" },
    h("div", { class: "grow" },
      h("div", { class: "row wrap" },
        h("span", { class: "title", text: login.username }),
        !login.enabled ? h("span", { class: "chip danger", text: "Disabled" }) : null,
        !login.has_password ? h("span", { class: "chip warn", text: "No password yet" }) : null,
        login.invite_open ? h("span", { class: "chip", text: `Sign-in link open until ${until(login.invite_expires_at)}` }) : null),
      h("div", { class: "meta", text: `Last sign-in ${when(login.last_login_at)} · ${plural(login.apps, "app")} signed in · since ${when(login.created_at)}` })),
    h("div", { class: "row wrap admin-actions" },
      h("button", { class: "btn small", type: "button", on: { click: () => passwordDialog(entry, login, reload) } }, "Set password…"),
      h("button", { class: "btn small", type: "button", on: { click: () => signInLink(entry, login, reload) } }, "Sign-in link"))));
  return h("section", { class: "section" },
    sectionHead("People"),
    rows.length ? h("ul", { class: "list card" }, rows)
      : h("div", { class: "notice", text: "No logins in this Library: its devices use tokens." }));
}

const KIND_LABELS = { token: "Token", app: "App", source_sync: "Source sync", web: "Browser", server: "Server" };
const PLATFORMS = { macos: "Mac", windows: "Windows", linux: "Linux", android: "Android", ios: "iPhone" };

function devicesSection(entry, reload) {
  const devices = entry.devices || [];
  const internal = devices.filter((device) => device.kind === "server");
  const ended = devices.filter((device) => device.kind !== "server" && !device.enabled);
  const shown = devices.filter((device) => (device.kind !== "server" || showServer) && (device.enabled || showSignedOut || device.kind === "server"));
  const toggle = (label, on, set) => h("label", { class: "row small muted" },
    h("input", { type: "checkbox", checked: on, on: { change: (event) => { set(event.target.checked); reload(); } } }),
    h("span", { text: label }));
  const rows = shown.map((device) => {
    const who = [KIND_LABELS[device.kind] || device.kind, PLATFORMS[device.platform] || device.platform, device.username]
      .filter(Boolean).join(" · ");
    const actions = device.actions.map((action) => {
      const labels = { rotate: "New token…", revoke: "Revoke…", enable: "Enable" };
      return h("button", { class: "btn small" + (action === "revoke" ? " danger" : ""), type: "button",
        on: { click: () => deviceAction(entry, device, action, reload) } }, labels[action]);
    });
    return h("li", { class: "admin-row" + (device.enabled ? "" : " admin-ended") },
      h("div", { class: "grow" },
        h("div", { class: "row wrap" },
          h("span", { class: "title", text: device.name || device.device_id }),
          h("span", { class: "chip", text: who }),
          device.enabled ? null : h("span", { class: "chip danger", text: device.signed_out_at ? "Signed out" : "Revoked" })),
        h("div", { class: "meta", text: `Last change sent ${when(device.last_change_at)} · added ${when(device.created_at)}` }),
        h("div", { class: "meta faint mono ellipsis", text: device.device_id + (device.user_agent ? ` · ${device.user_agent}` : "") })),
      actions.length ? h("div", { class: "row wrap admin-actions" }, actions) : null);
  });
  return h("section", { class: "section" },
    sectionHead("Devices",
      h("button", { class: "btn small", type: "button", on: { click: () => newDeviceDialog(entry, reload) } }, "Add device token…")),
    h("div", { class: "row wrap admin-toggles" },
      ended.length ? toggle(`Show signed-out and revoked (${ended.length})`, showSignedOut, (value) => { showSignedOut = value; }) : null,
      internal.length ? toggle(`Show the server's own devices (${internal.length})`, showServer, (value) => { showServer = value; }) : null),
    rows.length ? h("ul", { class: "list card" }, rows) : h("div", { class: "notice", text: "No devices to show." }));
}

function projectsSection(entry) {
  const projects = entry.projects || [];
  return h("section", { class: "section" },
    sectionHead("Projects"),
    entry.projects_error ? h("div", { class: "notice error", text: entry.projects_error }) : null,
    projects.length ? h("ul", { class: "list card" }, projects.map((project) => h("li", { class: "admin-row" },
      h("div", { class: "grow" },
        h("div", { class: "title", text: project.name }),
        h("div", { class: "meta", text: `${plural(project.documents, "document")} · ${plural(project.source_folders, "source folder")}` })))))
      : h("div", { class: "notice", text: "No Projects yet." }));
}

// ---------- Dialogs ----------

function secretField(value) {
  const input = h("input", { class: "input mono", type: "text", readonly: true, value, "aria-label": "Copy this" });
  input.addEventListener("focus", () => input.select());
  const copy = h("button", { class: "btn", type: "button" }, "Copy");
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(value);
      copy.textContent = "Copied";
    } catch {
      input.focus();
      input.select();
      copy.textContent = "Press ⌘C / Ctrl+C";
    }
  });
  return h("div", { class: "row" }, h("div", { class: "grow" }, input), copy);
}

function showSecret(title, lead, value, note) {
  return openDialog((close) => h("div", { class: "dialog-body admin-dialog" },
    h("h2", { text: title }),
    h("p", { class: "small", text: lead }),
    secretField(value),
    note ? h("p", { class: "small muted", text: note }) : null,
    h("div", { class: "dialog-actions" }, h("button", { class: "btn primary", type: "button", on: { click: () => close(true) } }, "Done"))));
}

function confirmDialog(title, text, action, danger = false) {
  return openDialog((close) => h("div", { class: "dialog-body admin-dialog" },
    h("h2", { text: title }),
    h("p", { class: "small", text }),
    h("div", { class: "dialog-actions" },
      h("button", { class: "btn ghost", type: "button", on: { click: () => close(false) } }, "Cancel"),
      h("button", { class: "btn primary" + (danger ? " admin-danger" : ""), type: "button", autofocus: true,
        on: { click: () => close(true) } }, action))));
}

/** A form dialog: fields built by `build`, `submit(values)` resolves or throws (its message is shown). */
function formDialog(title, lead, build, submitLabel, submit) {
  return openDialog((close) => {
    const status = h("div", { class: "form-error", role: "alert", hidden: true });
    const go = h("button", { class: "btn primary", type: "submit" }, submitLabel);
    const fields = build();
    const form = h("form", { class: "dialog-body admin-dialog" },
      h("h2", { text: title }),
      lead ? h("p", { class: "small muted", text: lead }) : null,
      fields.nodes, status,
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"), go));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      status.hidden = true;
      go.disabled = true;
      try {
        close(await submit(fields));
      } catch (error) {
        go.disabled = false;
        status.textContent = error instanceof AdminError ? describe(error) : error.message;
        status.hidden = false;
      }
    });
    return form;
  });
}

function passwordFields(labelPrefix = "New password") {
  const first = h("input", { class: "input", type: "password", autocomplete: "new-password", required: true, id: "admin-pw" });
  const again = h("input", { class: "input", type: "password", autocomplete: "new-password", required: true, id: "admin-pw2" });
  return {
    first, again,
    nodes: [
      h("div", { class: "field" }, h("label", { for: "admin-pw" }, labelPrefix), first),
      h("div", { class: "field" }, h("label", { for: "admin-pw2" }, "Again"), again),
    ],
    value() {
      if (first.value.length < MIN_PASSWORD) throw new Error(`A password has at least ${MIN_PASSWORD} characters.`);
      if (first.value !== again.value) throw new Error("The two passwords differ.");
      return first.value;
    },
  };
}

async function passwordDialog(entry, login, reload) {
  const done = await formDialog(`New password for ${login.username}`,
    `Their browser sessions end at once; they sign in again with this password.`,
    () => {
      const fields = passwordFields();
      const apps = h("input", { type: "checkbox", id: "admin-apps" });
      fields.apps = apps;
      fields.nodes.push(h("label", { class: "row small", for: "admin-apps" }, apps,
        h("span", { text: `Also sign out the apps signed in as ${login.username} (${login.apps})` })));
      return fields;
    },
    "Set password",
    (fields) => call(`libraries/${enc(entry.library_id)}/logins/${enc(login.username)}/password`, {
      method: "POST", body: { password: fields.value(), sign_out_apps: fields.apps.checked } }));
  if (!done) return;
  toast(`New password set for ${done.username}: ${plural(done.web_sessions_closed, "browser session")} ended, `
    + `${plural(done.apps_signed_out, "app")} signed out.`, "ok");
  reload();
}

async function signInLink(entry, login, reload) {
  try {
    const made = await call(`libraries/${enc(entry.library_id)}/logins/${enc(login.username)}/invite`, { method: "POST" });
    await showSecret(`Sign-in link for ${made.username}`,
      `Send this link to ${made.username}: it opens Thoughts and lets them choose a new password.`,
      made.invite_link,
      `It works once, until ${until(made.invite_expires_at)}. A new link replaces this one; their current password keeps working until they use it.`);
    reload();
  } catch (error) {
    if (error.status !== 401) toast(describe(error), "error");
  }
}

async function deviceAction(entry, device, action, reload) {
  const name = device.name || device.device_id;
  const path = `libraries/${enc(entry.library_id)}/devices/${enc(device.device_id)}/${action}`;
  if (action === "rotate") {
    const sure = await confirmDialog(`New token for ${name}?`,
      `${name} stops reaching this server at once, until it is set up with the new token. The new token is shown only once.`,
      "Make new token", true);
    if (!sure) return;
  } else if (action === "revoke") {
    const what = device.kind === "web" ? "This browser session ends." : `${name} stops reaching this server at once.`;
    const sure = await confirmDialog(`Revoke ${name}?`, `${what} Enable brings it back with the same token.`, "Revoke", true);
    if (!sure) return;
  }
  try {
    const answer = await call(path, { method: "POST" });
    if (action === "rotate") {
      await showSecret(`New token for ${name}`, `Set ${name} up with this token (device ID ${device.device_id}).`,
        answer.token, "Shown only now: copy it before you close this.");
    } else {
      toast(action === "revoke" ? `${name} is revoked.` : `${name} is enabled again.`, "ok");
    }
    reload();
  } catch (error) {
    if (error.status !== 401) toast(describe(error), "error");
  }
}

async function newDeviceDialog(entry, reload) {
  const made = await formDialog(`New device token in ${entry.name}`,
    "For a device set up with a token instead of signing in (a script, an agent, a computer without the app's sign-in).",
    () => {
      const name = h("input", { class: "input", type: "text", required: true, maxlength: "64", id: "admin-dev-name",
        placeholder: "Alex's laptop" });
      const id = h("input", { class: "input mono", type: "text", maxlength: "128", id: "admin-dev-id",
        placeholder: "made for you when empty", autocapitalize: "none", spellcheck: "false" });
      return { name, id, nodes: [
        h("div", { class: "field" }, h("label", { for: "admin-dev-name" }, "Name"), name),
        h("div", { class: "field" }, h("label", { for: "admin-dev-id" }, "Device ID (optional)"), id)] };
    },
    "Make token",
    (fields) => call(`libraries/${enc(entry.library_id)}/devices`, { method: "POST",
      body: { name: fields.name.value.trim(), device_id: fields.id.value.trim() || null } }));
  if (!made) return;
  await showSecret(`Token for ${made.name}`, `Device ID ${made.device_id}. Set the device up with this token.`,
    made.token, "Shown only now: copy it before you close this.");
  reload();
}

async function newPersonDialog() {
  const made = await formDialog("New person",
    "Makes an empty Library of their own on this server, with their login.",
    () => {
      const username = h("input", { class: "input", type: "text", required: true, maxlength: "32", id: "admin-user",
        autocapitalize: "none", spellcheck: "false", autocomplete: "off" });
      const link = h("input", { type: "radio", name: "admin-how", value: "link", checked: true, id: "admin-how-link" });
      const now = h("input", { type: "radio", name: "admin-how", value: "password", id: "admin-how-password" });
      const passwords = passwordFields("Password");
      const passwordBox = h("div", { class: "admin-password-box", hidden: true }, passwords.nodes);
      // Hidden fields must not be required, or the browser refuses the form without saying why.
      const flip = () => {
        passwordBox.hidden = !now.checked;
        passwords.first.required = passwords.again.required = now.checked;
      };
      flip();
      link.addEventListener("change", flip);
      now.addEventListener("change", flip);
      return { username, now, passwords, nodes: [
        h("div", { class: "field" }, h("label", { for: "admin-user" }, "Username"), username,
          h("span", { class: "small muted", text: "3 to 32 lowercase letters, digits, '.', '_' or '-'." })),
        h("label", { class: "row small", for: "admin-how-link" }, link, h("span", { text: "Give me a sign-in link: they choose their password" })),
        h("label", { class: "row small", for: "admin-how-password" }, now, h("span", { text: "Set their password now" })),
        passwordBox] };
    },
    "Make Library",
    (fields) => {
      const username = fields.username.value.trim().toLowerCase();
      if (!USERNAME.test(username)) throw new Error("A username has 3 to 32 lowercase letters, digits, '.', '_' or '-'.");
      const body = { username };
      if (fields.now.checked) body.password = fields.passwords.value();
      return call("people", { method: "POST", body });
    });
  if (!made) return;
  if (made.invite_link) {
    await showSecret(`${made.username}'s Library is ready`,
      `Send this link to ${made.username}: it opens Thoughts, where they choose their password.`, made.invite_link,
      `It works once, until ${until(made.invite_expires_at)}.`);
  } else {
    toast(`${made.username}'s Library is ready: they sign in with the password you set.`, "ok");
  }
  location.hash = `#library/${enc(made.library_id)}`;
}

// ---------- Routing ----------

function route() {
  if (!memoryToken) return showUnlock();
  const match = location.hash.match(/^#library\/(.+)$/);
  if (match) showLibrary(decodeURIComponent(match[1]));
  else showLibraries();
}

window.addEventListener("hashchange", route);
route();

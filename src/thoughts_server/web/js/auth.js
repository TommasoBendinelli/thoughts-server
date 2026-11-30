// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Signing in and out: POST /v1/web/login (username and password, or an invite and a new password,
// protocol/app-sign-in.md) or a pasted device token, GET /v1/web/session on start,
// POST /v1/web/logout, POST /v1/web/password.

import { ApiError, NetworkError, describeError, getJson, postJson, request, session } from "./api.js";
import { clear, h, openDialog, toast } from "./dom.js";

/**
 * Checks the stored token. Resolves true when it is valid (session fields refreshed), false when
 * it is missing or refused; a network failure rejects, so the app can offer to retry.
 */
export async function checkSession() {
  if (!session.token) return false;
  try {
    const info = await validateToken(session.token);
    session.update(info);
    return true;
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
      session.clear();
      return false;
    }
    throw error;
  }
}

/**
 * {device_id, username, library} for a token. GET /v1/web/session; a server without the web
 * login (404) is asked for its device sequence, which every device token may read.
 */
async function validateToken(token) {
  try {
    const info = await getJson("/v1/web/session", { token });
    // `web` is false for a device token of the Mac or the phone (protocol/web-app.md).
    return { device_id: info.device_id, username: info.username, library: info.library, web: info.web === true };
  } catch (error) {
    if (!(error instanceof ApiError) || (error.status !== 404 && error.status !== 405)) throw error;
  }
  const state = await getJson("/v1/device-sequence", { token });
  return { device_id: state.device_id, username: null, library: null, web: false };
}

export async function logout() {
  // Only a web session's device is disabled; a pasted Mac or phone token is just forgotten here.
  if (session.web) {
    try {
      await request("/v1/web/logout", { method: "POST" });
    } catch {
      // No network: the token is forgotten here anyway.
    }
  }
  session.clear();
}

/** Ends the session this browser still holds (a web session's device is disabled) before another one. */
async function endPreviousSession() {
  if (!session.token) return;
  if (session.web) {
    try {
      await request("/v1/web/logout", { method: "POST" });
    } catch {
      // The old session ends on its own after 30 days.
    }
  }
  session.clear();
}

/** The email a person without a login sends to ask for one (protocol/app-sign-in.md 5). */
export function accessRequestMailto(contact, server, username) {
  const body = `Hello,\n\nI would like to use the Thoughts server at ${server}. Could you send me an invite?\n\n`
    + `Username I would like: ${username || ""}\nMy name: \n`;
  return `mailto:${contact}?subject=${encodeURIComponent("Thoughts access request")}&body=${encodeURIComponent(body)}`;
}

/**
 * The sign-in screen. `connect` ({username, invite}) comes from the connect page of an invite link:
 * the username is filled in, and with an invite the person chooses a password (twice).
 */
export function renderLogin(root, onSignedIn, { message, connect } = {}) {
  clear(root);
  let mode = connect?.invite ? "invite" : "password";
  const error = h("div", { class: "form-error", role: "alert", hidden: !message }, message || "");
  const username = h("input", { class: "input", id: "login-user", name: "username", autocomplete: "username", autocapitalize: "none", spellcheck: "false", required: true, value: connect?.username || "" });
  const password = h("input", { class: "input", id: "login-pass", name: "password", type: "password", autocomplete: "current-password", required: true });
  const choose = h("input", { class: "input", id: "login-new", name: "new-password", type: "password", autocomplete: "new-password", minlength: 10 });
  const again = h("input", { class: "input", id: "login-again", name: "new-password-again", type: "password", autocomplete: "new-password" });
  const token = h("textarea", { class: "textarea mono", id: "login-token", name: "token", rows: 3, autocomplete: "off", spellcheck: "false", placeholder: "Paste a device token" });
  const submit = h("button", { class: "btn primary block", type: "submit" }, "Sign in");
  const passwordField = h("div", { class: "field" }, h("label", { for: "login-pass" }, "Password"), password);
  const inviteFields = h("div", { class: "field-group", style: "display:flex;flex-direction:column;gap:14px" },
    h("p", { class: "small muted" }, "You were invited. Choose a password of at least 10 characters; from now on you sign in with it, here and in the apps."),
    h("div", { class: "field" }, h("label", { for: "login-new" }, "Choose a password"), choose),
    h("div", { class: "field" }, h("label", { for: "login-again" }, "The same again"), again));
  const passwordFields = h("div", { class: "field-group", style: "display:flex;flex-direction:column;gap:14px" },
    h("div", { class: "field" }, h("label", { for: "login-user" }, "Username"), username),
    passwordField, inviteFields);
  const tokenFields = h("div", { class: "field", hidden: true },
    h("label", { for: "login-token" }, "Device token"), token,
    h("p", { class: "small muted" }, "A bearer token of one of your devices. It is kept in this browser until you sign out."));
  const toggle = h("button", { type: "button", class: "linklike small" }, "Sign in with a device token");
  // No account: where to ask for one (protocol/app-sign-in.md 5), filled in once GET /v1/ready answers.
  const access = h("p", { class: "small muted", style: "text-align:center;margin:0", hidden: true });
  let accessContact;

  const setMode = (next, { focus = true } = {}) => {
    mode = next;
    passwordFields.hidden = mode === "token";
    passwordField.hidden = mode !== "password";
    inviteFields.hidden = mode !== "invite";
    tokenFields.hidden = mode !== "token";
    toggle.textContent = mode === "token" ? "Sign in with username and password" : "Sign in with a device token";
    access.hidden = mode !== "password" || accessContact === undefined;
    username.required = password.required = mode === "password";
    error.hidden = true;
    if (focus) (mode === "token" ? token : mode === "invite" ? choose : username.value ? password : username).focus();
  };
  toggle.addEventListener("click", () => setMode(mode === "token" ? (connect?.invite ? "invite" : "password") : "token"));
  setMode(mode, { focus: false });
  if (message) error.hidden = false;

  const showError = (text) => { error.textContent = text; error.hidden = false; };
  // A token is one line: Enter signs in.
  token.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); submit.click(); }
  });

  const form = h("form", { class: "card login-card", novalidate: true },
    h("div", { class: "brand" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Thoughts" })),
    h("p", { class: "lead" }, "Your notes, Library and review cards."),
    error, passwordFields, tokenFields, submit,
    h("div", { style: "text-align:center" }, toggle), access);

  const showAccess = () => {
    if (accessContact) {
      const link = h("a", { href: accessRequestMailto(accessContact, location.origin, username.value.trim()) }, "Request access");
      access.replaceChildren("No account? ", link);
    } else {
      access.replaceChildren("No account? Ask the person who runs this server for an invite.");
    }
    access.hidden = mode !== "password";
  };
  username.addEventListener("input", () => { if (accessContact) showAccess(); });
  getJson("/v1/ready", { auth: false })
    .then((ready) => { accessContact = typeof ready?.access_contact === "string" ? ready.access_contact : null; showAccess(); })
    .catch(() => {});

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    submit.disabled = true;
    const label = submit.textContent;
    submit.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "Signing in…");
    try {
      if (mode === "password") {
        if (!username.value.trim() || !password.value) { showError("Enter your username and password."); return; }
        const answer = await postJson("/v1/web/login", { username: username.value.trim(), password: password.value }, { auth: false });
        await endPreviousSession();
        session.set({ ...answer, web: true });
      } else if (mode === "invite") {
        if (!username.value.trim() || !choose.value) { showError("Enter your username and choose a password."); return; }
        if (choose.value.length < 10) { showError("Use at least 10 characters."); return; }
        if (choose.value !== again.value) { showError("The two passwords differ."); return; }
        const answer = await postJson("/v1/web/login",
          { username: username.value.trim(), invite: connect.invite, new_password: choose.value }, { auth: false });
        await endPreviousSession();
        session.set({ ...answer, web: true });
      } else {
        const value = token.value.trim();
        if (!value) { showError("Paste a device token."); return; }
        const info = await validateToken(value);
        await endPreviousSession();
        session.set({ token: value, ...info });
      }
      password.value = choose.value = again.value = "";
      onSignedIn();
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401 && mode === "invite") {
        showError(failure.detail || "This invite does not work. It may have expired or been used already; ask for a new one.");
      } else if (failure instanceof ApiError && failure.status === 422 && mode === "invite") {
        showError(failure.detail || "The server refused this password.");
      } else if (failure instanceof ApiError && failure.status === 401) {
        showError(mode === "password" ? "Wrong username or password." : "The server does not accept this token.");
      } else if (failure instanceof ApiError && failure.status === 429) {
        const wait = failure.retryAfter;
        showError("Too many attempts. " + (wait ? `Try again in ${wait >= 90 ? Math.ceil(wait / 60) + " minutes" : wait + " seconds"}.` : "Try again later."));
      } else if (failure instanceof ApiError && failure.status === 404 && mode !== "token") {
        showError("This server has no web sign-in yet. Use a device token instead.");
      } else if (failure instanceof NetworkError) {
        showError("Cannot reach the Thoughts server.");
      } else {
        showError(describeError(failure));
      }
    } finally {
      submit.disabled = false;
      submit.textContent = label;
    }
  });

  root.append(h("div", { class: "login" }, form));
  setTimeout(() => (mode === "invite" ? choose : username.value ? password : username).focus());
}

export function changePasswordDialog() {
  return openDialog((close) => {
    const error = h("div", { class: "form-error", role: "alert", hidden: true });
    const current = h("input", { class: "input", id: "pw-current", type: "password", autocomplete: "current-password", autofocus: true });
    const next = h("input", { class: "input", id: "pw-new", type: "password", autocomplete: "new-password", minlength: 10 });
    const again = h("input", { class: "input", id: "pw-again", type: "password", autocomplete: "new-password" });
    const save = h("button", { class: "btn primary", type: "submit" }, "Change password");
    const form = h("form", { class: "dialog-body", novalidate: true },
      h("h2", { text: "Change password" }),
      error,
      h("div", { class: "field" }, h("label", { for: "pw-current" }, "Current password"), current),
      h("div", { class: "field" }, h("label", { for: "pw-new" }, "New password"), next),
      h("div", { class: "field" }, h("label", { for: "pw-again" }, "New password again"), again),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(null) } }, "Cancel"), save));
    const fail = (text) => { error.textContent = text; error.hidden = false; };
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      error.hidden = true;
      if (!current.value || !next.value) return fail("Fill in both passwords.");
      if (next.value !== again.value) return fail("The new passwords differ.");
      if (next.value.length < 10) return fail("Use at least 10 characters.");
      save.disabled = true;
      try {
        await postJson("/v1/web/password", { current_password: current.value, password: next.value });
        toast("Password changed");
        close(true);
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 403) fail("The current password is wrong.");
        else if (failure instanceof ApiError && failure.status === 404) fail("This server cannot change passwords yet.");
        else if (failure instanceof ApiError && failure.status === 422) fail(failure.detail || "The server refused this password.");
        else fail(describeError(failure));
      } finally {
        save.disabled = false;
      }
    });
    return form;
  });
}

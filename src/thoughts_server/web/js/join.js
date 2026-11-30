// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The page of an invitation to a shared Project (protocol/project-links.md 14.4): /app/join.html#<secret>.
// The secret is read from the fragment, which never reaches the server in the address; it is sent only in the
// body of the two requests below. Choosing a username and password makes the person's Thoughts account, and the
// Project is shared with it; someone who already has an account signs in with it instead, and the Project is added
// to it. The page then offers the Thoughts app and this server's web app, as an invite link does.

import { KEYS } from "./api.js";
import { h } from "./dom.js";

const DESKTOP_RELEASES = "https://github.com/TommasoBendinelli/thoughts-desktop/releases";
const USERNAME = /^[a-z0-9][a-z0-9._-]{2,31}$/;
const TOKEN = /^[A-Za-z0-9_-]{32,128}$/;

function secret() {
  const value = location.hash.replace(/^#/, "");
  return TOKEN.test(value) ? value : null;
}

async function post(path, body) {
  const response = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer",
  });
  let value = {};
  try { value = await response.json(); } catch { /* an empty or non-JSON answer */ }
  if (!response.ok) {
    const error = new Error(value.detail || `The server answered ${response.status}.`);
    error.code = value.error_code;
    throw error;
  }
  return value;
}

function brand() {
  return h("div", { class: "brand" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Thoughts" }));
}

function downloads() {
  return h("p", { class: "small muted", style: "text-align:center" },
    "No Thoughts app yet? ",
    h("a", { href: DESKTOP_RELEASES, target: "_blank", rel: "noopener noreferrer" }, "Get Thoughts for Mac and Windows"),
    ".");
}

function card(...children) {
  return h("div", { class: "login" }, h("div", { class: "card login-card" }, brand(), ...children));
}

function problem(root, text) {
  root.replaceChildren(card(h("div", { class: "form-error", role: "alert" }, text), downloads()));
}

function joined(root, answer) {
  const server = location.origin;
  const app = "thoughts://connect?" + new URLSearchParams({ server, username: answer.username }).toString();
  const useInBrowser = () => {
    try {
      sessionStorage.setItem(KEYS.connect, JSON.stringify({ username: answer.username, invite: null }));
    } catch {
      // Without session storage the web app still opens; the person signs in there.
    }
    location.assign("./");
  };
  // The secret is spent: it leaves the address bar.
  history.replaceState(null, "", location.pathname);
  const lead = answer.existing_account
    ? `“${answer.project_name}” is now in your account ${answer.username}. Sync in Thoughts to see it.`
    : answer.shared
      ? `Your account ${answer.username} is ready, and “${answer.project_name}” is shared with you.`
      : `Your account ${answer.username} is ready.`;
  root.replaceChildren(card(
    h("p", { class: "lead" }, lead),
    answer.shared ? null : h("div", { class: "form-error", role: "alert" },
      `“${answer.project_name}” could not be shared yet (${answer.share_error || "unknown reason"}). Tell ${answer.inviter}.`),
    h("p", { class: "small muted" }, "Sign in with your username and password in the Thoughts app or in the browser."),
    h("a", { class: "btn primary block", href: app }, "Open in Thoughts"),
    h("button", { class: "btn block", type: "button", on: { click: useInBrowser } }, "Use in the browser"),
    downloads()));
}

function form(root, token, invitation, existing = false) {
  const username = h("input", { id: "join-username", type: "text", autocomplete: "username", autocapitalize: "none",
    spellcheck: "false", required: true, maxlength: "32" });
  const password = h("input", { id: "join-password", type: "password",
    autocomplete: existing ? "current-password" : "new-password", required: true });
  const again = existing ? null : h("input", { id: "join-again", type: "password", autocomplete: "new-password", required: true });
  const error = h("div", { class: "form-error", role: "alert", hidden: true });
  const submit = h("button", { class: "btn primary block", type: "submit" }, existing ? "Add to my account" : "Create my account");
  const show = (text) => { error.textContent = text; error.hidden = !text; };
  const onSubmit = async (event) => {
    event.preventDefault();
    const name = username.value.trim().toLowerCase();
    if (!USERNAME.test(name)) return show("A username has 3 to 32 lowercase letters, digits, '.', '_' or '-'.");
    if (again && password.value !== again.value) return show("The two passwords differ.");
    show("");
    submit.disabled = true;
    try {
      const body = { token, username: name, password: password.value };
      if (existing) body.existing = true;
      joined(root, await post("/v1/project-invitations/accept", body));
    } catch (failure) {
      show(failure.code === "username_taken"
        ? `${failure.message} If it is yours, choose “I already have a Thoughts account” below.`
        : failure.message);
      submit.disabled = false;
    }
  };
  const other = h("button", { class: "btn ghost block", type: "button", id: "join-switch",
    on: { click: () => form(root, token, invitation, !existing) } },
    existing ? "Make a new account instead" : "I already have a Thoughts account");
  root.replaceChildren(card(
    h("p", { class: "lead" }, `${invitation.inviter} shared “${invitation.project_name}” with you.`),
    h("p", { class: "small muted" }, existing
      ? "Sign in with your Thoughts account: the project is added to it."
      : "Choose a username and a password for your Thoughts account."),
    h("form", { on: { submit: onSubmit } },
      h("div", { class: "field" }, h("label", { for: "join-username" }, "Username"), username),
      h("div", { class: "field" }, h("label", { for: "join-password" }, "Password"), password),
      again ? h("div", { class: "field" }, h("label", { for: "join-again" }, "Password again"), again) : null,
      error, submit),
    other,
    downloads()));
  username.focus();
}

async function render(root) {
  const token = secret();
  if (!token) return problem(root, "This invitation link is incomplete. Ask the person who sent it for a new one.");
  try {
    const invitation = await post("/v1/project-invitations/lookup", { token });
    if (invitation.state === "accepted") {
      return problem(root, `This invitation was already used${invitation.accepted_username ? " by " + invitation.accepted_username : ""}. Sign in to Thoughts instead.`);
    }
    if (invitation.state !== "pending") {
      return problem(root, "This invitation has expired or was withdrawn. Ask for a new one.");
    }
    form(root, token, invitation);
  } catch (failure) {
    problem(root, failure.message);
  }
}

render(document.getElementById("app"));

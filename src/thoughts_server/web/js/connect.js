// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The connect page of an invite link (protocol/app-sign-in.md): /app/connect.html#server=…&username=…&invite=…
// The fragment is read here and never sent to the server. The page offers the Thoughts app
// (thoughts://connect), this server's web app, and the downloads. It never signs in by itself.

import { KEYS } from "./api.js";
import { h } from "./dom.js";

const DESKTOP_RELEASES = "https://github.com/TommasoBendinelli/thoughts-desktop/releases";
const USERNAME = /^[a-z0-9][a-z0-9._-]{2,31}$/;
const INVITE = /^[A-Za-z0-9_-]{16,128}$/;

/** {server, username, invite?} from the fragment, or null when the link is incomplete. */
function readLink() {
  const params = new URLSearchParams(location.hash.replace(/^#/, ""));
  const username = (params.get("username") || "").trim().toLowerCase();
  const invite = params.get("invite") || "";
  let server;
  try {
    const url = new URL(params.get("server") || "");
    if ((url.protocol !== "https:" && url.protocol !== "http:") || url.username || url.password) return null;
    server = url.origin;
  } catch {
    return null;
  }
  if (!USERNAME.test(username) || (invite && !INVITE.test(invite))) return null;
  return { server, username, invite: invite || null };
}

function appLink({ server, username, invite }) {
  const query = new URLSearchParams({ server, username });
  if (invite) query.set("invite", invite);
  return "thoughts://connect?" + query.toString();
}

/** Hands the username and invite to this server's web app, which shows its sign-in with them. */
function useInBrowser(link) {
  try {
    sessionStorage.setItem(KEYS.connect, JSON.stringify({ username: link.username, invite: link.invite }));
  } catch {
    // Without session storage the web app still opens; the person signs in there.
  }
  location.assign("./");
}

function render(root) {
  const link = readLink();
  const brand = h("div", { class: "brand" }, h("img", { src: "icon.svg", alt: "" }), h("span", { text: "Thoughts" }));
  const downloads = h("p", { class: "small muted", style: "text-align:center" },
    "No Thoughts app yet? ",
    h("a", { href: DESKTOP_RELEASES, target: "_blank", rel: "noopener noreferrer" }, "Get Thoughts for Mac and Windows"),
    ".");
  if (!link) {
    root.replaceChildren(h("div", { class: "login" }, h("div", { class: "card login-card" }, brand,
      h("div", { class: "form-error", role: "alert" },
        "This link is incomplete. Ask the person who sent it for a new one."),
      downloads)));
    return;
  }
  const sameServer = link.server === location.origin;
  const browser = sameServer
    ? h("button", { class: "btn block", type: "button", on: { click: () => useInBrowser(link) } }, "Use in the browser")
    // The link names another server: its own connect page offers its web app.
    : h("a", { class: "btn block", href: link.server + "/app/connect.html" + location.hash, rel: "noreferrer" }, "Use in the browser");
  root.replaceChildren(h("div", { class: "login" }, h("div", { class: "card login-card" },
    brand,
    h("p", { class: "lead" }, link.invite
      ? `You are invited to Thoughts as ${link.username}. Choose your password when you sign in.`
      : `Sign in to Thoughts as ${link.username}.`),
    h("div", { class: "field" },
      h("label", {}, "Server"),
      h("div", { class: "notice mono", style: "word-break:break-all", text: link.server })),
    h("p", { class: "small muted" }, "Check that this is the server you expect before you sign in."),
    h("a", { class: "btn primary block", href: appLink(link) }, "Open in Thoughts"),
    browser,
    downloads)));
}

render(document.getElementById("app"));
window.addEventListener("hashchange", () => render(document.getElementById("app")));

<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Web app and web sign-in

Capability `web_app_v1`. The server serves a browser client at `/app/` and lets people sign in to it
with a username and password. A signed-in browser is a device of the person's Library, like the Mac or
the phone, and uses the same API with its own bearer token.

## Files

`GET /app` redirects (308) to `/app/`. `GET /app/<path>` serves the file `<path>` of the server's
`web/` folder (`index.html` for `/app/`); anything outside that folder, or of a type not in the
server's list (HTML, JavaScript, CSS, JSON, SVG, PNG, icons, WOFF2, text, source maps), is `404`.
These paths need no token. Every file is sent with:

- `Content-Security-Policy: default-src 'self'; script-src 'self'; worker-src 'self' blob:;
  style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:;
  connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`
- `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`,
  `Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=()`, `Cache-Control: no-cache`.

So the client has no inline scripts, loads nothing from another host, and talks only to this server.

## HTML pages

The PDF viewer makes a page's web links (opened in a new tab) and `thoughts-html:` links clickable. A
`thoughts-html:` link opens the folder's page (`GET /v1/html-pages?folder=`, html-pages.md; the PDF's own
`source_resources` when the list lacks it):

- A live page (`live_url`, or a `thoughts-live-page` meta element in its HTML; html-live-pages.md) opens
  its address in a new browser tab (`target=_blank`, `rel=noopener noreferrer`), since the policy above
  forbids framing another origin. The first time for an origin the app asks "This page loads <origin>
  from the network. Open it?" (Open / Cancel) and remembers Open in this browser's `localStorage`
  (`thoughts.web.live_page_origins`); then it says "Opened in a new tab".
- An embedded page, a snapshot included, is shown in a frame with an empty `sandbox` (no scripts, its own
  origin) whose policy is the app's, so nothing loads from the network; the bar says it is shown without its
  scripts, or which address and time a snapshot is of. Pages over 25 MB are left to the apps.

## Logins

A login is a username and a password stored in the Library's `web_logins` table (migration
`0035_web_logins`; invites since `0036_app_sign_in`). The desktop and phone apps sign in with the same
logins (`POST /v1/apps/sign-in`, protocol/app-sign-in.md). A username has 3 to 32 characters:
lowercase letters, digits, `.`, `_`, `-`, starting with a letter or digit; it is not case-sensitive
(stored lowercase). A password has 10 to 256 characters and is stored only as an scrypt hash (N=2^15,
r=8, p=1, 16-byte salt). A username must be unique on the server: one present in two Libraries signs in
to neither (the router logs an error).

### `POST /v1/web/password`

Creates a login or gives it a new password. Body: `{"password", "username"?, "current_password"?}`.

- From any device of the Library that is not a web session (the Mac, the phone, the connector):
  `username` names the login to create or reset; no current password is needed, because holding a
  device token of the Library is the authority.
- From a web session: only its own login, and `current_password` must be right (`403` otherwise;
  wrong ones count toward the address's lockout below). `username` is ignored.

A new password disables every other web session of the login (`204`). `422`: a password of the wrong
length, or a missing or invalid username. To let a person choose their own password instead, a device
gives the login an invite (`POST /v1/apps/invites`, protocol/app-sign-in.md 2).

### `POST /v1/web/login`

No token. Body: `{"username", "password"}`, or with an invite `{"username", "invite", "new_password"}`,
at most 4 KiB. `200`:
`{"token", "device_id", "username", "library": {"id", "name"}}` with `Cache-Control: no-store`. The
token is shown only here. `401` `{"detail": "Wrong username or password"}` for a wrong password, an
unknown or invalid username, or a disabled login alike, after the same scrypt work. A login made by an
invite has no password until the invite is used, so no password signs in to it. Five failures from
one address in 15 minutes, or twenty for one username from anywhere in an hour, answer `429` with
`Retry-After` for 15 minutes.

With an invite, `new_password` (10 to 256 characters) becomes the login's password and the invite
ends; the session opens as for a password. `401` `{"detail": "This invite does not work. It may have
expired or been used already; ask for a new one."}` for an invite that does not match, has expired
(7 days after it was made) or was used, after the same scrypt work. Like any new password, it disables
the login's other web sessions. `422` for both `password` and `invite`, neither, or an invite without
a valid `new_password`. Failures count toward the same limits.

The web app's sign-in screen offers this when the connect page of an invite link
(`/app/connect.html#server=…&username=…&invite=…`) hands it the username and invite (in
`sessionStorage`, never in the address of `/app/`): it asks for the password twice.

Each success creates a device `web-<16 hex>` named `Web browser (<username>)` and a `web_sessions` row
tying it to the login (with the first 200 characters of the `User-Agent`). A session ends 30 days after
its sign-in: its device is disabled and requests are answered `401` "The web session has ended; sign
in again". At most two password checks run at once (each costs about 32 MiB of scrypt work); a login
that waits more than 10 seconds for one is answered `503` with `Retry-After: 5`. Paths under `/app`
take no request body (`413`). On a server with several
Libraries the router sends the request to the Library that holds the username, and to the default
Library when none does, whatever token the request carries.

### `GET /v1/web/session`

Any device token. `{"device_id", "username", "web", "library": {"id", "name"}}`: `web` is true and
`username` the login for a web session; for other devices `web` is false and `username` null.

### `POST /v1/web/logout`

A web session's token. Disables its device (`204`); the token no longer authenticates. Other devices
get `409`.

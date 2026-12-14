<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Server admin

Capability: `server_admin_v1` (GET /v1/health), announced only by the server's own Library and only
when an admin token is set.

The person who runs the server sees every Library on it in Thoughts Web, at `/app/admin.html`, with
its numbers (Projects, documents, review cards, notes, stored bytes, devices, browser sessions,
shared Projects, last change). The page can also:

- set a login's password;
- make a new sign-in link for a login;
- add a device with its own token, give a device a new token, revoke a device and enable it again;
- make a new person: an empty Library of their own, with their login.

The page never reads a Library's content: no sources, PDFs, comments, review cards or notes, only
how many there are, and the Projects' names.

## 1. The admin token

One token for the whole server, separate from every device token. The server keeps only its SHA-256
(64 lowercase hex digits) in `THOUGHTS_ADMIN_TOKEN_SHA256` in `server.env`. A value that is not 64 hex
digits stops the server at start. Without the variable, every `/v1/admin/` route answers `404` and
the capability is not announced.

```bash
sudo /srv/thoughts/venv/bin/thoughts-admin admin-token --env-file /etc/thoughts/server.env
sudo systemctl restart thoughts-api
```

`thoughts-admin admin-token` makes a new random token (`secrets.token_urlsafe(32)`) and prints it
once on stdout; instructions go to stderr. With `--env-file` it writes the hash line into that file.
It keeps the file's other lines, its owner and its mode, and replaces an earlier hash line. Without
`--env-file` it prints the line to add. The command needs no database and no settings, so it runs as
root. Running it again replaces the token; the old one stops working at the restart.

Only the default Library (`server_owner`) answers admin routes. Every other Library is derived with
no admin token (`libraries.derive_settings`). The multi-Library router sends every `/v1/admin/` path
to the default Library, whatever token it carries.

## 2. Requests

Every route takes `Authorization: Bearer <admin token>`. The token is compared in constant time
(`hmac.compare_digest` of the SHA-256 digests).

- No token configured, or a Library that is not the server's own: `404`.
- Wrong or missing token: `401 Wrong admin token`, counted per client address.
- 5 wrong tokens within 900 s block that address for 900 s: `429` with `Retry-After`. This limiter is
  separate from the device-token one (`THOUGHTS_AUTH_*`).

The `/v1/admin/` prefix is public to the request guard (no device token), with a body limit of 16 KiB.
The routes are not in the OpenAPI schema. The browser page keeps the token in `sessionStorage` of its
tab only; it sends no cookies (`credentials: "omit"`), and **Lock** forgets the token.

## 3. Routes

All paths are under `/v1/admin/`. `{library}` is a Library ID (`default`, a registry name, `acct-<12 hex>`).

| Route | Answer |
|---|---|
| `GET libraries` | `{libraries: [summary], totals, can_add_people}` |
| `GET libraries/{library}` | the summary with `projects`, `logins` and `devices` (3.1) |
| `POST people` | `201 {library_id, username, invite_link, invite_expires_at}` (3.2) |
| `POST libraries/{library}/logins/{username}/password` | `{username, web_sessions_closed, apps_signed_out}` (3.3) |
| `POST libraries/{library}/logins/{username}/invite` | `{username, invite_link, invite_expires_at}` |
| `POST libraries/{library}/devices` | `201 {device_id, name, token}` (3.4) |
| `POST libraries/{library}/devices/{device}/rotate` | `{device_id, token}` (3.4) |
| `POST libraries/{library}/devices/{device}/revoke` | `204` |
| `POST libraries/{library}/devices/{device}/enable` | `204` |

An unknown Library, login or device answers `404`.

### 3.1 Summaries

A summary is `{library_id, name, default, people, stats, last_activity_at, error}`, where `people`
lists the enabled logins' usernames. The default Library is named
"The server's own Library" when the registry gives it no name. `stats` holds:

- `projects`;
- `documents` (publications);
- `review_cards` (not deleted);
- `notes` (agent notes not deleted);
- `objects` and `stored_bytes` (the object store);
- `devices` (enabled, neither browser sessions nor the server's own);
- `web_sessions`;
- `shared_projects` (open Project links).

`last_activity_at` is the time of the Library's newest accepted operation. A Library whose numbers
cannot be read gets `error` (otherwise `null`) and zeros instead of failing the whole list; if only its
Projects cannot be read, it gets `projects_error`. `totals` counts `libraries` and `people` and sums
`projects`, `documents`, `review_cards`, `notes`, `stored_bytes`, `devices` and `web_sessions`.

The detail adds:

- `projects`: `[{project_id, name, documents, source_folders}]`, by name (source folders besides the
  default one).
- `logins`: `{username, enabled, has_password, created_at, last_login_at, invite_open,
  invite_expires_at, apps}`.
- `devices`: `{device_id, name, kind, enabled, created_at, last_change_at, username, platform,
  signed_out_at, user_agent, actions}`.

A device's `kind`:

| kind | what it is | actions |
|---|---|---|
| `server` | one of the server's own devices (`thoughts-review-worker`, `thoughts-project-link-*`, …) | none |
| `app`, `source_sync` | an app signed in with a login | `revoke` / `enable` |
| `web` | a browser session (`web-*`) | `revoke` / `enable` |
| `token` | a device made with its own token (`thoughts-admin create-device`, bootstrap tokens, this page) | `rotate`, `revoke` / `enable` |

A signed-in app or browser gets its token by signing in, so a new token for it would reach nobody:
`rotate` answers `409` for every kind but `token`. Revoke and enable answer `409` for `server` devices.

### 3.2 New person

Body: `{username, password?}`. The username follows the sign-in rules: 3 to 32 characters, lowercase
letters, digits, `.`, `_` or `-`, starting with a letter or digit; otherwise `422`. A username any
Library holds, enabled or not, answers `409`.

The server makes an empty Library the way a sign-up does (`account_libraries.create`,
protocol/project-links.md 14): the `acct-<12 hex>` schema and folder, the migrations, an entry in
`THOUGHTS_ACCOUNT_LIBRARIES_FILE`. The API serves the new Library at once, and the workers within
seconds. It writes the Library's claim and the login. Then:

- With `password`, the login has that password (the password rules of protocol/web-app.md; `422`
  otherwise), and `invite_link` is `null`.
- Without `password`, the login gets a sign-in link valid for 7 days, with which the person chooses
  their own password.

A server without `THOUGHTS_ACCOUNT_LIBRARIES_FILE`, or one serving a single Library, answers `503`,
and `can_add_people` is `false`.

### 3.3 Password and sign-in link

The password route sets the password (the rules of protocol/web-app.md) and ends the login's open
sign-in link, since that link would set another password. It also closes the login's browser
sessions. With `sign_out_apps: true` it also signs out the apps signed in with the login (their
devices are disabled, as **Sign out** does), and the person signs them in again with the new
password.

The invite route makes a new sign-in link, which replaces an earlier one. The current password keeps
working until the link is used.

### 3.4 Device tokens

Body for a new device: `{name, device_id?}`. Without `device_id` the server picks `admin-<8 hex>`. An
ID has 1 to 128 letters, digits, `.`, `_` or `-` (`422` otherwise); one the Library already has
answers `409`.

A new or rotated token is in the answer once and never again; the server keeps only its SHA-256.
Rotating changes the token of the same device, which keeps its history. Revoking disables the device,
so its token is refused from the next request. Every change reaches the token routing at once.

## 4. The page

Thoughts Web shows **Server admin** in the account menu when `/v1/health`, asked with that browser's
device token, lists `server_admin_v1`, which happens only for the server's own Library. The page
works without it: anyone can open `/app/admin.html`, and nothing happens without the admin token.
Secrets the server returns (tokens, sign-in links) are shown once with **Copy**. Rotate, Revoke and
signing out apps ask first.

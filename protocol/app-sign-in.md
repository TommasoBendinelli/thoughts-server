<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Signing in apps, invites and devices

Capability `app_sign_in_v1`. Until now a person joined a server by receiving device tokens through a
side channel and pasting them into each app. With this capability an app (desktop or phone) signs in
with the same username and password as the web app (protocol/web-app.md), and the server issues the
app its own device tokens. A new person gets an invite link instead of tokens. Every signed-in device
is listed and can be signed out.

Existing device tokens keep working; nothing here changes how a device with a token is authenticated.

## 1. Signing in an app: `POST /v1/apps/sign-in`

No token. At most 4 KiB. On a server with several Libraries the router sends the request to the
Library that holds the username, exactly as for `POST /v1/web/login`.

Body:

```json
{"username": "alex", "password": "…", "device_name": "Alex's MacBook Pro", "platform": "macos"}
```

or, with an invite (section 2), instead of `password`:

```json
{"username": "alex", "invite": "…", "new_password": "…", "device_name": "Alex's Pixel", "platform": "android"}
```

- `platform`: `macos`, `windows`, `linux`, `android` or `ios`.
- `device_name`: 1 to 64 characters after trimming, no control characters; shown in device lists.
- `new_password` follows the password rule of web-app.md (10 to 256 characters).

`200`, with `Cache-Control: no-store`:

```json
{
  "username": "alex",
  "library": {"id": "…", "name": "…"},
  "devices": {
    "app": {"device_id": "macos-1a2b3c4d5e6f7a8b", "token": "…"},
    "source_sync": {"device_id": "macos-sync-9c8d7e6f5a4b3c2d", "token": "…"}
  }
}
```

- Desktop platforms (`macos`, `windows`, `linux`) get two devices: `app`, which the app uses for
  everything, and `source_sync`, which publishes source folders (the desktop's `thoughts-source-sync`
  secret). Phones get `app` only.
- Device ids are `<platform>-<16 hex>` and `<platform>-sync-<16 hex>`; their names are `device_name`
  and `device_name (source sync)`.
- The tokens are shown only in this answer. They do not expire; they end when the device is signed
  out (section 3) or disabled by the operator.
- Each signed-in device gets a `login_devices` row: device id, username, kind (`app` or
  `source_sync`), platform, device name, created at, the app device it belongs to (for `source_sync`),
  signed out at.

Errors, all after the same scrypt work as a web login and counted in the same limits (five failures
per address in 15 minutes, twenty per username per hour, `429` with `Retry-After`):

- `401 {"detail": "Wrong username or password"}`: wrong password, unknown or disabled login.
- `401 {"detail": "This invite does not work. It may have expired or been used already; ask for a new one."}`:
  an invite that does not match, has expired or was used.
- `422`: a missing or invalid field (the detail says which), or both `password` and `invite`.
- `503` with `Retry-After: 5`: too many password checks at once (as for web logins).

Signing in with an invite sets the login's password to `new_password`, ends the invite, and from then
on the login signs in with that password, in apps and in the browser alike. Like any new password
(web-app.md), it ends the login's open web sessions; its signed-in apps stay signed in.

## 2. Invites

An invite lets a person choose their own password on first sign-in, so no password or token ever has
to be sent to them. It is a random code (32 bytes, URL-safe base64) stored only as a SHA-256 digest
on the login, with an expiry 7 days after it was made. A login has at most one invite: a new one
replaces the old one. A login with an open invite and no password signs in only with the invite.

### `POST /v1/apps/invites`

From any device of the Library that is not a web session. Body `{"username"}`. Creates the login if
it does not exist (with no password: it cannot sign in until the invite is used), or gives an existing
one a new invite (its password keeps working until the invite is used). `200`, with
`Cache-Control: no-store`:

```json
{"username": "alex", "invite": "…", "expires_at": "2026-11-25T18:00:00Z",
 "link": "https://thoughts.example.org/app/connect.html#server=https%3A%2F%2Fthoughts.example.org&username=alex&invite=…"}
```

The link's address is the server's public address: `THOUGHTS_PUBLIC_BASE_URL` when set, else the
request's scheme and host. The invite is in the fragment, so opening the link never sends it to the
server or its logs. `422` for an invalid username; `409` when the username belongs to another Library;
`403` from a web session.

From the command line, on the server: `thoughts-admin [--library NAME] invite USERNAME [--server URL]`
prints the same link (its address: `--server`, else `THOUGHTS_PUBLIC_BASE_URL`).
`deploy/fedora/create-library.sh NAME --apply --login USERNAME` ends by writing such a link to
`/root/thoughts-library-NAME-invite.txt` (root only) instead of handing out tokens.

### The connect page: `/app/connect.html`

A static page of the web app. It reads `server`, `username` and `invite` from the fragment and offers:

- **Open in Thoughts**: `thoughts://connect?server=…&username=…&invite=…`, which the desktop app and
  the phone app register;
- **Use in the browser**: the web app's sign-in with the invite, asking for a new password;
- **Get Thoughts**: the latest `mac-*`, `windows-*` and Android releases.

The web app's `POST /v1/web/login` also accepts `{"username", "invite", "new_password"}` with the same
meaning as in section 1.

### `thoughts://connect`

`thoughts://connect?server=<address>&username=<name>[&invite=<code>]`. An app that opens it shows its
sign-in with the server and username filled in, and with an invite asks the person to choose a password
(twice). It never signs in by itself: the person presses Sign In. The server address is shown, so a link
to an unexpected server is visible.

## 3. Devices

### `GET /v1/apps/devices`

From any device of the Library. `200`:

```json
{"devices": [{"device_id": "macos-…", "name": "Alex's MacBook Pro", "platform": "macos", "kind": "app",
              "username": "alex", "created_at": "…", "last_seen_at": "…", "signed_out_at": null,
              "current": true}]}
```

It lists signed-in apps (`login_devices`, `app` kind only: a `source_sync` device goes with its app)
and open web sessions (`platform` `web`, `kind` `web`), newest first. Devices given out as tokens
before this capability are not listed, nor are devices that were signed out or disabled (so
`signed_out_at` is `null` in this list). `last_seen_at` is the device's last authenticated request when
the server records it, else `null` (this server does not record it). `current` marks the device asking
(for a `source_sync` device: its app).

### `POST /v1/apps/devices/{device_id}/sign-out`

From a device of the Library that is not a web session, or from a web session of the same login, or by
a device on itself. Disables the device (and the `source_sync` device that belongs to it), sets
`signed_out_at`, and answers `204`. `404` for a device that is not listed by `GET /v1/apps/devices`;
`403` from a web session for a device of another login.

## 4. What clients show

- **Sign-in screen** (desktop: at first start when no token is stored for the configured server, and
  from the Server dialog; phone: Settings › Server): Server address, filled with the app's default
  and checked as it is typed against `GET /v1/ready` ("Thoughts server found" / "No Thoughts server at
  this address" / "This server is too old for signing in; ask for a device token" when
  `app_sign_in_v1` is missing); Username; Password; Sign In. With an invite: Choose a password, the
  same again, Sign In.
- The device name defaults to the computer's or phone's own name; the person can change it.
- After signing in the app stores the tokens where it keeps device tokens today and connects without
  asking the person to quit and reopen.
- A device token can still be entered by hand, behind "Use a device token instead".
- **Devices**: the list of section 3 with Sign Out for each, and Sign Out for this device.

## 5. Asking for a login

There is no sign-up: a person gets a login from an invite (section 2). A person who has none asks the
person who runs the server for one.

The server names where to ask in `GET /v1/ready` (no token needed), as `access_contact`: the email
address set by `THOUGHTS_ACCESS_CONTACT`, or `null` when it is unset or not a plain address
(`name@host.tld`, no display name, no spaces). Anyone who can reach the server can read it.

On the sign-in screen (password mode; not with an invite or a device token), every client shows:

- with an address: "No account? **Request access**". It opens the person's email program with a new
  message to that address, subject `Thoughts access request`, and the body

  ```
  Hello,

  I would like to use the Thoughts server at <server address>. Could you send me an invite?

  Username I would like: <the username typed, if any>
  My name:
  ```

  The person sends it themselves; nothing goes to the server. The owner answers with an invite link:
  **Share…** on a Project, or `thoughts-admin invite USERNAME`.
- without one: "No account? Ask the person who runs this server for an invite."

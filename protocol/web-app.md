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

The PDF viewer offers Like, Dislike and Comment… on a selection (Comment… where the server advertises
`document_feedback_kinds_v1`), and Draw on its bar: the pen tools of a live page (colours, Eraser, Pan,
Undo, Clear, Feedback…, Cancel, Save) over every page. Save sends one drawing per page drawn on
(document-feedback.md 10, needs `document_feedback_drawing_v1`), and the viewer shows the drawings made
on the version on screen, from any app; tapping one shows its feedback, star and Delete. A Shift tap
(Shift pressed and let go on its own within 800 ms, with no other key, click or wheel turn meanwhile) is
Draw, and the next one Save, or the end of drawing when nothing was drawn; Shift held, or with a click or a
key, stays plain Shift. Only where drawings can be saved, and only in the viewer in front.

The PDF viewer makes a page's web links (opened in a new tab) and `thoughts-html:` links clickable. A
`thoughts-html:` link opens the folder's page (`GET /v1/html-pages?folder=`, html-pages.md; the PDF's own
`source_resources` when the list lacks it):

- A live page (`live_url`, or a `thoughts-live-page` meta element in its HTML; html-live-pages.md) opens
  through the server where it advertises `live_page_views_v1` (html-live-pages.md 6): in a full-window
  frame of the server's `/live/<view>/` address with a bar (title, "Live · <address>", Draw, Feedback, Reload,
  Open directly, Close) and Like, Dislike, Comment… on a selection, each with the feedback editor above. Without it, or when the
  server does not show that host, it opens its address in a new browser tab (`target=_blank`,
  `rel=noopener noreferrer`), since the policy above forbids framing another origin. Either way, the
  first time for an origin the app asks "This page loads <origin> from the network. Open it?" (Open /
  Cancel) and remembers Open in this browser's `localStorage` (`thoughts.web.live_page_origins`); a tab
  then says "Opened in a new tab".
- Draw opens the pen tools. Draw with a mouse, pen or touch, and scroll with the wheel or Pan.
  Save adds the drawing to Feedback. Without a PDF or server support, Download saves a PNG instead.
  A Shift tap, heard by Thoughts Web or by the page, is Draw and the next one Save, as on a PDF (where
  drawings can be saved; never a Download).
- `/app/?url=<address>` (or `/app/?<address>`, the address as typed after the `?`) opens that address as a
  live page once signed in (html-live-pages.md 6.4).
- An embedded page, a snapshot included, is shown in a frame with an empty `sandbox` (no scripts, its own
  origin) whose policy is the app's, so nothing loads from the network; the bar says it is shown without its
  scripts, or which address and time a snapshot is of. Pages over 25 MB are left to the apps.

## Open in Thoughts Desktop

The PDF viewer bar has "Open in Thoughts Desktop" ("Open in Desktop" on a narrow window; none on a phone
or a touch-only tablet). It links the document, at the page on screen, in the form the Mac and Windows
apps open and the server's `GET /open/document/{document_id}` page offers:

    thoughts://open/document/<document_id>?page=<N>&first=1&version=<sha256>

`document_id` is the publication's (`GET /v2/library`), else the Project catalogue's; `version` is the
SHA-256 of the PDF on screen, so an app whose copy is another version opens page N with a note that the
pagination may have changed. Without both the link is not shown. A browser with no app for `thoughts:`
does nothing; when the page keeps the focus 1.5 s after the click, the app says Thoughts Desktop is
needed on this computer, signed in to this Library.

## Agent proposals

Where the server advertises `web_proposal_decisions_v1` (web-proposals.md), the app shows and decides
pending agent edit proposals; without it nothing about proposals is shown.

- The Library list says "N proposals" on a document's row (and the sum on its Project's row), from
  `GET /v1/agent-proposals/summary`. Clicking it opens the document with its proposals.
- The viewer bar has "Proposals (N)" while the document has any. It opens a panel beside the PDF (over it
  on a narrow window), read from `GET /v1/agent-proposals?filename=`: per proposal its file and line,
  when it was made, its explanation, "By <conversation>" (a Claude Code session opens in a new tab), and
  the changed words in one of three views remembered in `localStorage` (`thoughts.web.proposals.view`):
  Inline (removed words struck through in red, added words in green; long unchanged runs fold to "…"),
  Side by side (Original and Proposed), and LaTeX (the source text exactly). Inline and Side by side show
  TeX's escaped characters as the PDF does. Proposals whose markup cannot be decided here are listed with
  their file and line, to be fixed on the Mac.
- While the panel is open, the PDF marks each proposal's text (`places`) in purple; clicking a mark
  scrolls to its proposal, and Show in PDF does the opposite.
- Accept and Reject decide one proposal; Accept all and Reject all (after a confirmation) send every
  listed proposal in one request. A decision is `POST /v1/agent-proposal-decisions`, under the outbox's
  `navigator.locks` lock "thoughts-web-outbox" so it does not race the outbox for a device sequence; it is
  never queued offline. After it the list is loaded again and the panel says what happens to the PDF:
  "The PDF already shows the accepted text." (`render_impact` `anchor_only`), or "The PDF is being
  rebuilt…" and, once `/v2/library` has a new version of the PDF (checked every 4 s for up to 6 minutes),
  "The rebuilt PDF is ready. Show it", which opens it. Undo calls
  `POST /v1/agent-proposal-resolutions/{operation_id}/undo`.
- When the source changed since the list was loaded (`source_changed`), nothing is decided: the panel says
  so and loads the list again.

## Feedback editor

The web's feedback editor is the desktop's (document-feedback.md 9, 12, 14): a popover next to the
passage with the quote, the kinds (Like, Dislike, Comment; Question only on a record that already is
one, so old questions stay readable and editable, but no new ones are made), a star toggle (☆ / ★, not
on a comment), "Your comment", Add Picture… (needs `document_feedback_pictures_v1`), "Created …,
edited …" and Delete; Resolve or Reopen on a question or a comment; Change passage on a PDF.

- Like and Dislike save the record at once, as before, then open the editor on it with the cursor in
  the comment. Comment… opens it with Comment chosen and saves nothing until there is text or a
  picture. Clicking a highlight (or an entry of a live page's Feedback list) opens it on that record.
- There is no Save or Cancel: what the editor shows is written when it closes (Esc, a click outside,
  ⌘/Ctrl+Enter, the window losing focus, the tab being hidden) and at once on a kind, the star or a
  picture. Each write is an edit of the same record (revision + 1, `updated_at` after the stored one,
  `origin_id`), never a delete and a new record. Changing the kind follows document-feedback.md 9: a like or a
  dislike loses `kind` and `resolved_at`, a comment loses its star. An emptied question or comment is
  not written; Delete removes it.
- Add Picture… takes a file, a paste or a drop, scales it to 2048 px on the longer side at most
  (PNG, GIF and BMP as PNG, others as JPEG), uploads it with `POST /v1/objects` and adds it to `pictures`
  (at most 8). A thumbnail opens the picture; × takes it off the record.
- Delete writes the tombstone at once and offers Undo for 5 s (revision + 1, not deleted).
- Change passage (PDF only): the bar asks to "Select the new passage", then Save passage writes a new
  record on the new selection with the old one's kind, star, comment, pictures and `resolved_at`, and
  the old record's tombstone, as one batch, with Undo. Live pages leave it to the apps: their passage
  is a quote and a page state, not a place in a file.
- Drawings keep their own card (star and Delete).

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

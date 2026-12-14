<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Live HTML pages and snapshots

Capability `html_live_pages_v1`. A folder's HTML pages (protocol/html-pages.md: self-contained
`.html` files at `<folder>/tex/support/html/`, linked from notes with `thoughts-html:<path>`) are
*embedded*: their HTML travels with the Library and is shown sealed off from the network. A *live*
page instead names the address of a page that runs elsewhere (a training dashboard, a local tool),
and readers load that address, so it is always current. A live page can be turned into an embedded
page by taking a snapshot of it, and back.

## 1. A live page

A live page is an ordinary HTML page of the folder (same path rules, same `thoughts-html:` link, same
sync) whose HTML is this stub:

```html
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="thoughts-live-page" content="http://localhost:18770/">
<title>Training curves</title></head>
<body><p>Live page: <a href="http://localhost:18770/">http://localhost:18770/</a>.
It opens in Thoughts, on a device that can reach this address.</p></body></html>
```

- The address (`content` of `thoughts-live-page`) is an absolute `http` or `https` URL of at most 2048
  characters, with no user name or password in it. Any host is allowed, `localhost` and private
  addresses included: such a page opens only where that address can be reached.
- The stub is at most 8 KiB and holds nothing else that a reader runs (no `<script>`, `<iframe>`,
  `<frame>`, `<object>` or `<embed>` element, `on…` attribute or `javascript:` link); the title is the
  page's name in lists and tabs.
- A reader that knows live pages finds the `thoughts-live-page` meta element in the page's HTML and
  loads the address instead of the stub. A reader that does not shows the stub, which says where the
  page is.
- Because the link stays `thoughts-html:<path>`, a note's link does not change when a page becomes
  live or embedded.

## 2. Showing a live page (readers)

- **Ask once per address origin.** The first time a live page of a given origin (scheme, host, port)
  is opened on a device, the reader asks: "This page loads <origin> from the network. Open it?"
  (Open / Cancel), and remembers Open for that origin on that device. An agent cannot make a reader
  load an address the user never agreed to.
- **No bridge.** A live page is shown like a browser tab: it may use the network, run its scripts and
  navigate within itself, but it gets none of Thoughts' page bridge (no review cards, no passage
  feedback, no selection actions, no file access) and its own non-persistent web storage. Opening a
  link to another origin goes to the system browser.
- **Unreachable.** When the address cannot be loaded, the reader says so plainly ("This live page is at
  http://localhost:18770/, which this device cannot reach.") with Retry, instead of an empty view.
- **Bar.** The view shows a thin bar: "Live · <address>" with Reload and, where the reader can save
  pages, Take Snapshot.
- Drawing on the page (document-feedback.md §10.1, a drawing on a snapshot of what is shown) works as
  for embedded pages. Review cards and passage feedback need an embedded page.

## 3. Snapshots

**Take Snapshot** saves what the live page shows now as an embedded page at the same path:

- The reader serializes the rendered page into one self-contained HTML file: scripts removed, every
  `<canvas>` replaced by an `<img>` of its pixels (`data:` PNG), stylesheets inlined, images and fonts
  inlined as `data:` URLs (same rules and size limit as any embedded page, 100 MB).
- It adds `<meta name="thoughts-live-source" content="<address>">` and
  `<meta name="thoughts-snapshot-at" content="<RFC 3339 UTC>">` to the head, and a visible line at the
  top: "Snapshot of <address>, <local date and time>".
- The file replaces the page (the stub) the way any page is replaced (the Mac writes it into the folder
  and Sync publishes it; agents use `add_html_page` with `replace`). From then on the page is embedded:
  sealed off, cards and feedback work, and the PDFs that link it rebuild as for any changed page.
- **Go Live Again** on an embedded page that has `thoughts-live-source` writes the stub of §1 back
  with that address.

## 4. Server

- The HTML page checks (html-pages.md) accept a live stub and a snapshot like any page. A page with a
  `thoughts-live-page` meta element that is not a stub of §1 (over 8 KiB, an address §1 does not
  allow, two addresses, something a reader runs) is refused: `422 invalid_html_page`, the `detail`
  saying why.
- The folder's page listing (`GET` of the folder's HTML pages, the `html_pages` agent tool) adds
  `"live_url"` for a live page and `"snapshot_of"` (the `thoughts-live-source` address) plus
  `"snapshot_at"` for a snapshot (`null` when the page has no `thoughts-snapshot-at`); both are read
  from the page's own HTML. An embedded page that is not a snapshot has neither.
- `/v1/ready` and `/v1/health` list `html_live_pages_v1`.

## 5. Agents

- `add_live_page(folder, name, url, title, replace=false)` writes the stub of §1 as the page `<name>.html`
  (validating the address as in §1) and answers the page's `thoughts-html:` link. With `replace` it
  turns an embedded page into a live one.
- `html_pages` shows which pages are live (and their addresses) and which are snapshots.
- Agents cannot take snapshots (that needs the page rendered on a device); they can replace a live
  page with their own embedded HTML through `add_html_page`.

## 6. Live pages through the server

Goal: open a live page in Thoughts Web, from a browser that cannot reach its
address, with Thoughts' feedback on it; only for addresses in the person's own Library.

A browser on another network cannot load a live page at a private address, and Thoughts Web cannot frame
another origin. So the server can show a live page itself: it fetches the page from its site and answers
it from its own address, sealed off from Thoughts.

### 6.1 Which pages

- Only **live pages of the asking device's own Library** (§1 stubs listed by `GET /v1/html-pages`), and only
  on **hosts the server's operator allowed for that Library**: `THOUGHTS_LIVE_PAGE_PROXY`, Library IDs with
  their hosts, `*.domain` for any host below `domain`: `default=box.example.ts.net,*.lab.example;other=x.example`
  (as written in a systemd environment file), or the same as JSON, `{"default": ["box.example.ts.net"]}`.
  A Library not named has no views; an invalid value turns views off.
  The list keeps the server from fetching addresses its operator never meant it to reach (its own network,
  for instance) for a Library that may add live pages of any address (§1).
- `/v1/ready` and `/v1/health` list `live_page_views_v1` only for a Library with allowed hosts, and with it
  `live_page_checks_v1` (§6.5).
- `POST /v1/live-pages/view {url, path?}` (device token) answers `{view, open, expires_in, page}`: `view` a
  random token, `open` the path to show (`/live/<view>/<path>?<query>#<fragment>` of `url`), `page` the live
  page (`path`, `folder`, `sha256`, `title`, `live_url`). The page is the one named by `path` when it is a live
  page of the same origin (the page the reader opened), else the one whose address is the longest start of
  `url`, else the first of that origin by path. Refusals: `422 invalid_live_page_address`, `403
  live_page_views_off`, `403 live_page_host_not_allowed` (checked before the Library, so an address the
  server never shows is not offered to be added), `404 not_a_live_page`.
- A view lasts 12 hours, in the server process's memory (a restart ends views; readers ask again). It
  reaches one origin: the scheme, host and port of its page's address.

### 6.2 What a view answers

`/live/<view>/<rest>` needs no device token: the view token in the path is the key (a page's own requests,
its forms and scripts, carry none). The server asks `<origin>/<rest>?<query>` with the same method and passes
on only `Accept`, `Accept-Language`, `Content-Type`, `X-Requested-With` and the body (at most 10 MB), never
cookies or credentials. It does not follow redirects: one to the same origin is answered inside the view, one
elsewhere as it is. Answers over 50 MB, and a site that does not answer in 20 s, are a 502 page saying so.

Every answer carries:

- `Content-Security-Policy: sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox
  allow-modals allow-downloads; frame-ancestors 'self'`: without `allow-same-origin`, the page runs in an
  opaque origin even when opened on its own, so it cannot read Thoughts Web's storage (its sign-in) or call
  the API as the user. Only Thoughts Web may frame it.
- `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and
  `Access-Control-Allow-Origin: *` (the opaque page's fetches of its own files are cross-origin; the token in
  the path is what grants them). The site's `Content-Type`, `Content-Disposition`, `Content-Language` and
  `Last-Modified` are passed on; its cookies, policies and framing rules are not.
- In HTML (not UTF-16/32), root-relative and same-site absolute `src`, `href`, `action`, `formaction`,
  `poster`, `data` and CSS `url(...)` addresses are rewritten into the view, and one script of the server's
  comes first in the head: `/live/<view>/__thoughts__/bridge.js`. CSS answers get the same `url(...)`
  rewriting. Relative addresses need nothing.
- The views' paths are never rewritten as Library folders (the folder-alias middlewares skip `/live/`).

### 6.3 Adding an address

`POST /v1/live-pages {folder, url, title?}` (device token) writes the stub of §1 as a page of a source folder
(`<folder>/tex/support/html/<name>.html`, the name from the title, made unique), as `set_pages` writes any page,
and answers `{path, link, page, existing}`. When the folder already has a live page of that address (without
its fragment) it answers that page with `existing: true`. Without a title the host and path are the title.

### 6.4 Thoughts Web

- Live pages of the Library (rows, `thoughts-html:` links) open through a view when the server advertises
  `live_page_views_v1`, after the one ask per origin of §2. A refused view (views off, a host not allowed)
  falls back to a new browser tab.
- `/app/?url=<address>`, or `/app/?<address>` (as typed, the address's own `#fragment` included), is kept in
  `sessionStorage` through the sign-in and taken off the address bar; once signed in the app opens it. The
  user typed it, so there is no ask. An address that is not a live page of the Library offers "Add to your
  Library?" (a Project and a title; §6.3), then opens it; a host the server does not show offers a new tab.
- While a live page is open, the app adds `live` (the page's current address: the path, query and fragment
  the bridge reports, on the page's own site) and `livePath` (the Library entry) to the current tab’s hash
  route. Reloading the app requests a fresh view of that address after sign-in and scrolls back to where
  the reader was (kept in `sessionStorage` for the address); a link opens at the top. The view's Reload
  also requests a fresh view of the current address (a view ends after 12 hours or a server restart) and
  scrolls back. A page that keeps its view in its address (a chosen tab, dataset or filter in its query or
  fragment) thus comes back as the reader left it. The temporary view token stays out of the app URL.
  Closing removes both parameters and keeps the underlying tab, including any PDF and page number.
- **The bridge.** The script of §6.2 maps the page's root-relative and same-site addresses in `fetch`,
  `XMLHttpRequest`, `EventSource`, `sendBeacon` and `history.pushState`/`replaceState` into the view, and
  posts the selection to the frame's parent: `{thoughtsLivePage: 1, type: "selection", text (≤ 4000),
  prefix, suffix (32 characters each, the page's text without scripts and styles), hash (location.hash),
  rect}`. `ready` (with `place` and `hash`) comes first; `place` messages follow each change of the page's
  address without a load (`pushState`, `replaceState`, Back, a new fragment). `place` is the address
  relative to the view, path after `/live/<view>/` plus query and fragment (`envs/?env=Wing#agents`); the
  parent resolves it against the page's origin and ignores one of another origin. `shiftTap` tells a Shift
  tap heard in the page (Shift pressed and let go on its own within 800 ms, no other key, click or wheel
  meanwhile), which starts drawing or saves it in Thoughts Web as a tap it hears itself. From the parent's origin
  it accepts `clear` (remove the selection), `position` (report document size and scroll offsets), `scroll`
  (move by a delta), `restore` (scroll to `x`, `y`, again as the page grows, until the reader scrolls,
  clicks or types, or for ten seconds) and `snapshot` (render a band of the page). Unlike §2.1 the page can see
  this script, as a browser has no isolated world: it gives the page nothing it could not do itself
  (posting to its parent), and Thoughts Web treats what it posts as an offer the user acts on.
- Thoughts Web accepts messages only from its frame's window and only of these shapes, and offers Like,
  Dislike, Question…, Comment… on a selection. The record is §2.1's: `view: "html_attachment"`,
  `anchor.html_attachment` the stub's `path` and `sha256`, the quote, `page_state.hash`, and `anchor.pdf` a
  PDF of the page's folder (one whose `source_resources` list the page, else the folder's first by name);
  without one the bar says "Feedback needs a PDF in this page's Project." No picture (a browser cannot take
  one of another origin's frame), and quotes are not marked on the page (§2.1). The bar's Feedback lists the
  page's records.
- Draw uses the parent’s own canvas. The bridge reports `position` on scroll and resize. For a save,
  the parent requests a full-width band by ID, top, width, height and scale. The bridge can return
  only the page's rendering. The parent accepts raw RGBA pixels for the pending ID at the expected
  dimensions, makes the PNG and saves it with the strokes (document-feedback.md §10.1). The page
  receives no strokes or saved feedback. Its rendering can omit external resources or differ from
  the browser view. During drawing, right-click the canvas or choose Feedback to add or edit a comment.
  Save sends that comment with the drawing in one feedback record. Saved drawings open with their
  comments on their snapshots from Feedback. Cancel or Escape on the canvas discards the draft
  and its comment immediately. Leaving or reloading the page also skips the confirmation prompt.
- **Clear all feedback** asks before removing all items listed for this Library page, including drawings.
  It syncs a deletion for each record. Undo restores them with another revision for each within five seconds.
- The frame has no `sandbox` attribute: the answer's own `sandbox` policy seals the page, and some embedded
  browsers refuse to load a frame the attribute puts in an opaque origin.


### 6.5 Whether the server reaches a page

Goal: every Thoughts client opens live pages through the server, so a page the server
reaches opens on every device that reaches Thoughts, and the Library's dot says whether the server reaches it.

- `POST /v1/live-pages/check {urls}` (device token; from 1 to 50 addresses, else `422 invalid_request`)
  answers `{views, pages}`, one entry per address in the order sent: `{url, state, status, detail,
  checked_at}`. The states:
  - `answering`: the site answered the server's `GET` of the address (without its fragment) within 5 s with
    any status but a gateway's 502/503/504: a sign-in page, a 404 or a redirect (not followed) count, as the
    page then opens. `status` is that status.
  - `not_answering`: no answer within 5 s, a refused or unresolved address, or a 502/503/504 from a gateway
    whose site is down (`tailscale serve`, a reverse proxy). `detail` says which.
  - `not_allowed`: the server never shows the address as written: an invalid address (§1) or a host not in
    §6.1's list. The site is not asked. For `localhost` and loopback addresses `detail` says that they name
    the server's own computer, and to add the page under an address the server reaches (such as the
    tailnet's).
  - `not_a_live_page`: no live page of the Library has that origin. The site is not asked, so the check
    cannot be used to probe other addresses.
  - `views_off`, for every address with `views: false`, when the Library has no allowed hosts. Clients then
    check from their own device as before.
- An answer is kept 60 s per Library and address without its fragment, so a Library list that asks again
  soon does not reach the sites again, and addresses that differ only in their fragment are asked once. At
  most 6 sites are asked at a time. `checked_at` (UTC) is when the site was asked; it is null when nothing
  was asked.
- Clients show `answering` green, `not_answering` grey and `not_allowed` red, with `detail` as the tooltip,
  and open live pages through a view (§6.1) whenever the server advertises `live_page_views_v1`.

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

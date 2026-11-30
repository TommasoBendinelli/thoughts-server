<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Problem reports

Capability: `problem_reports_v1` (GET /v1/health).

A person tells the person who runs the server about a problem, or an idea, from the app they are
using. The app adds a picture of its own window and its own recent logs; before sending it shows
what it adds, and the person can leave either out. The server keeps every report, whichever Library
it comes from, and the devices of one Library (the server's own, normally the first) read them in
Thoughts Web under **Problem reports**.

## 1. Storage

One folder for the whole server, `THOUGHTS_PROBLEM_REPORTS_ROOT` (default `<state root>/problem-reports`
of the default Library), one folder per report:

    <report id>/report.json      the record (2.2)
    <report id>/screenshot.png   or .jpg, when one was sent
    <report id>/logs/<n>.txt     each log, after secrets were taken out (2.3)

A report id is `<UTC yyyymmddThhmmssZ>-<8 hex>`. A report is written to a hidden `.incoming-<id>`
folder and renamed into place. `THOUGHTS_PROBLEM_REPORTS_LIBRARY` names the Library whose devices
read them (default: the default Library). `THOUGHTS_PROBLEM_REPORTS_QUOTA_BYTES` (default 2 GiB)
limits the folder; past it the server refuses new reports with `507 no_room`. Reports are kept
until someone removes them on the server; the apps can only mark them handled.

## 2. Sending

`POST /v1/problem-reports` with any device token, a JSON body of at most 24 MB:

```json
{
  "kind": "problem",
  "description": "What happened, in the person's words",
  "context": "Library · Project CSEM · reader: notes.pdf page 4",
  "client_time": "2026-11-26T09:41:00+01:00",
  "app": {"name": "thoughts-desktop", "version": "2026.11.26.1", "platform": "macos",
          "os": "macOS 26.1", "device": "MacBook Pro"},
  "screenshot": {"data": "<base64 of a PNG or JPEG>"},
  "logs": [{"name": "developer-current.jsonl", "text": "..."}]
}
```

- `kind` is `problem` (default) or `idea`. `description` is required, at most 20,000 characters.
- `screenshot` and `logs` may be null or left out. The picture is at most 12 MB, PNG or JPEG by its
  bytes (the server does not trust a stated type). At most 8 logs, 8 MB together.
- Answer `201 {report_id, received_at, redactions}`. Refusals carry `error_code`:
  `description_required`, `description_too_long`, `invalid_kind`, `invalid_screenshot`,
  `screenshot_too_large` (413), `invalid_logs`, `logs_too_large` (413), `report_too_large` (413),
  `too_many_reports` (429: 30 per device per day), `no_room` (507).

### 2.1 What the apps add

- The picture is of the app's own window only (never the whole screen), scaled so its longer side is
  at most 2560 pixels.
- Logs are the app's own: the desktop's developer log (the newest part) and recent Sync runs; the
  phone's recent Sync runs and its own logcat lines. Each app keeps the tail it sends to a few MB.
- An app redacts what it knows to be secret before sending; the server redacts again (2.3).

### 2.2 The record

`report.json` holds everything sent except the picture and the logs, plus `report_id`,
`received_at`, `status` (`new` or `handled`), `status_changed_at`, `redactions`, and `sender`:
`{library_id, device_id, device_name, username}` (`username` is the login a device was signed in
with, or null for a device made from a token).

### 2.3 Secrets

The server replaces with `[removed]`, in the description, the context and every log: Authorization
headers and bearer tokens, values of keys named like a token, password, secret, API key, cookie or
invite code, secret query parameters (`token`, `code`, `secret`, `key`, `invite`, `password`) and the
secret part of `thoughts://connect` and `/app/connect.html#` / `/app/join.html#` links.
`redactions` counts the replacements.

## 3. Reading

For the devices of the reading Library (others get 403):

- `GET /v1/problem-reports/access` (any device): `{can_send: true, can_read}`.
- `GET /v1/problem-reports?status=all|new|handled&limit=100`: `{reports: [summary], counts: {new, handled}}`,
  newest first; a summary is `{report_id, received_at, status, kind, summary (first line of the
  description), username, library_id, device_name, app, has_screenshot, logs (count)}`.
- `GET /v1/problem-reports/{id}`: the record (2.2).
- `GET /v1/problem-reports/{id}/screenshot`: the picture.
- `GET /v1/problem-reports/{id}/logs/{index}`: one log, `text/plain; charset=utf-8`.
- `POST /v1/problem-reports/{id}/status {status: "new" | "handled"}`: the summary.

Thoughts Web lists them under the account menu's **Problem reports** (only shown when `can_read`).

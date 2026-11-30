<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# App updates

Capability: `app_updates_v1` (GET /v1/health, GET /v1/ready).

A Library's own channel of Android builds of the Thoughts app. A person who builds the phone app
with their own settings (their push configuration, their server) cannot publish those builds on the
public releases; instead a device of their Library uploads each APK to the server, and every device
of the same Library lists the builds and downloads them. No other Library on the server sees them:
a phone of another Library finds an empty channel and keeps using the public releases.

The phone checks a build before it installs it: the SHA-256 of the downloaded bytes against
`sha256`, and the APK's signing certificate against `signing_sha256` and against the certificate of
the app already installed. The server keeps and serves bytes; it never reads inside an APK.

## 1. Storage

Each Library keeps its own channel in its own state folder, one folder per platform:

    <state root>/app-updates/android/index.json         the builds (2), newest first
    <state root>/app-updates/android/<sha256>.apk       each build's bytes
    <state root>/app-updates/android/.lock              held while the channel changes
    <state root>/app-updates/android/.incoming-<hex>.apk an upload while it arrives

`THOUGHTS_APP_UPDATES_ROOT` moves the default Library's channel (default `<state root>/app-updates`).
A Library from the registry (`THOUGHTS_LIBRARIES_FILE`, or one made by accepting an invitation)
always keeps its channel inside its own root: `<root>/state/app-updates`, or the same place relative
to its root as the default Library's when that is inside the default Library's roots; never in the
default Library's folder. So a device token of one Library never reaches another Library's builds:
the router hands each request to the application of the token's Library, and that application
knows only its own folder.

`index.json` is written to a temporary file and renamed into place; an upload is written to a
hidden `.incoming-<hex>.apk` file in the same folder and renamed to `<sha256>.apk` when it is
complete, so a reader never sees half of either; an upload left by a request that never finished
is removed when a new build is published a day or more later. One change at a time (a lock in the process and a `flock` on
`.lock`). Only the newest 3 builds stay: when a 4th comes, the oldest file and record are deleted.
`THOUGHTS_APP_UPDATES_MAX_BYTES` (default 300 MiB, 314572800 bytes) is the largest APK for every
Library, so a channel holds at most 3 of them.

## 2. Listing

`GET /v1/app-updates/android` with any device token of the Library:

```json
{
  "platform": "android",
  "builds": [
    {
      "version_code": 2147,
      "version_name": "3.0.2147",
      "sha256": "<64 lowercase hex: the SHA-256 of the APK>",
      "size_bytes": 48211337,
      "signing_sha256": "<64 lowercase hex: the SHA-256 of the signing certificate>",
      "notes": "What changed, in the uploader's words (may be empty)",
      "published_at": "2026-11-30T09:41:00Z",
      "url": "/v1/app-updates/android/<sha256>.apk"
    }
  ]
}
```

Newest first (highest `version_code`); `builds` is empty when nobody of the Library uploaded one.
`url` is relative to the server's address. `published_at` is when the server accepted the upload,
UTC, to the second.

## 3. Uploading

`PUT /v1/app-updates/android?version_code=N&version_name=S&signing_sha256=H[&notes=T]` with any
device token of the Library, the raw APK as the body (`Content-Type:
application/vnd.android.package-archive`):

- `version_code`: the APK's `versionCode`, a whole number from 1 to 2147483647.
- `version_name`: its `versionName`, 1 to 64 printable characters (no line breaks).
- `signing_sha256`: the SHA-256 of its signing certificate, 64 hex digits in any case, with or without
  colons (as `apksigner verify --print-certs` or `keytool` print it); stored as lowercase hex without
  colons.
- `notes`: optional, at most 4,000 characters. The whole request line, query included, must stay under
  the server's limit (about 16 KB), so long notes are best kept to plain ASCII.

The server reads the body as it arrives into the channel's folder, computing its SHA-256 and size,
and holds no database connection meanwhile. Then:

- The same bytes already listed (same `sha256`): `200` with that build's record, unchanged (the
  repeat's parameters are not used). An upload may be repeated safely.
- `version_code` not above the newest listed build's: `409 version_not_newer`. A rebuilt APK needs a
  new version code; to replace a build uploaded by mistake, delete it first (5).
- Otherwise the file is renamed into place, the record added and `201` answers with it (2). Builds
  beyond the newest 3 are deleted.

Refusals are `{"detail": "...", "error_code": "..."}`:

| Status | `error_code` | When |
| --- | --- | --- |
| 401 | (none) | no device token of this Library |
| 409 | `version_not_newer` | see above |
| 413 | `apk_too_large` | over `THOUGHTS_APP_UPDATES_MAX_BYTES`, by `Content-Length` before the body is read, or as it arrives |
| 422 | `apk_invalid` | the body does not start with `PK\x03\x04` (every APK is a ZIP archive), or is empty |
| 422 | `invalid_version_code`, `invalid_version_name`, `invalid_signing_sha256`, `invalid_notes` | a parameter is missing or out of range; checked before the body is read |
| 507 | `no_room` | the server's disk is full |
| 500 | `channel_unreadable` | `index.json` cannot be read (changed by hand); every route of the channel answers so until it is fixed |

A `Content-Length` more than 1 MiB above the limit is refused even earlier, by the server's request
guard, with a plain-text `413` and no `error_code`; a client should go by the status.

## 4. Downloading

`GET /v1/app-updates/android/<sha256>.apk` with any device token of the Library: the APK's bytes,
`Content-Type: application/vnd.android.package-archive`, `Content-Length`, `ETag: "<sha256>"`,
`Content-Disposition: attachment; filename="Thoughts-<version_name>.apk"` (characters other than
letters, digits, `.`, `_` and `-` in the version name become `_`). Range requests are answered
(`206`), so a phone may resume a download. Never compressed on the way. `404 build_not_found` for a
`sha256` the Library's channel does not list.

## 5. Deleting

`DELETE /v1/app-updates/android/<sha256>` with any device token of the Library: `204`; the build's
record and file are gone. `404 build_not_found` when it is not listed. Its version code is free again
once a lower build is the newest.

## 6. The phone

When the server lists `app_updates_v1`, the phone's update check asks this channel first. A build is
worth offering when its `version_code` is above the installed app's and its `signing_sha256` is the
installed app's signing certificate (Android refuses an update signed with another one). The phone
installs it only if the SHA-256 of the downloaded bytes equals `sha256` and the APK's own signing
certificate equals `signing_sha256`. With no such build (an empty channel, or a server without
`app_updates_v1`) the phone uses the public releases.

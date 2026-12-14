<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Several Libraries on one server

One server serves several people. Each person has their own Library, with their own sources, PDFs, comments, review cards and devices. Everyone uses the same address, the server's `THOUGHTS_PUBLIC_BASE_URL` (here `https://thoughts.example.org`); a device's token decides which Library it reaches, and a sign-in's username decides it for the apps (protocol/app-sign-in.md).

## How it works

- **The default Library** is production's: the database, folders and tokens configured in `/etc/thoughts/server.env`. Without a registry, the server behaves exactly as a single-Library server.
- **Further Libraries** are listed in `/etc/thoughts/libraries.json` (`THOUGHTS_LIBRARIES_FILE`). Each one has:
  - its own PostgreSQL database, `thoughts_lib_<name>`, owned by the `thoughts` role;
  - its own folders under `/srv/thoughts/libraries/<name>/` (`objects`, `state`, `worktree`), laid out like production's.
- **The API** (`thoughts_server.multi_library`) runs one complete application per Library in the same process.
  - A request goes to the Library whose device table contains its token's SHA-256 digest.
  - A request without a token, or with an unknown token, goes to the default Library. That covers `/v1/health`, and an unknown token gets a 401 from the default Library, including its failed-authentication lockout.
  - A token registered in two Libraries works in neither.
  - A sign-in (`POST /v1/web/login`, `POST /v1/apps/sign-in`) has no token: it goes to the Library that holds its username. A username in two Libraries signs in to neither, and an invite for a username another Library holds is refused (`409`).
  - A device created while the server runs is routed within 5 seconds.
- **Each worker service** (build, export, anchor, review) starts one child process per Library (`thoughts_server.library_supervisor`) and restarts any child that exits. Each child's environment names only its own Library's database and folders, so it is a single-Library worker in every respect, renderer and helpers included.
- **The API's start** (`ExecStartPre`) runs `alembic upgrade head` for production, then `thoughts-admin upgrade-library-databases` for every other Library.
- **Shared** between Libraries: the code, the toolchain, the limits, the agent keys and the address. Nothing a Library stores is readable through another Library's token: separate database, separate object store, separate folders.
- **One documented crossing: shared Projects.** An administrator may link one Project of a Library to the Library of a second person (`thoughts-admin share-project`, `protocol/project-links.md`). The API process then runs a link service that reads both databases and copies that Project's sources, the objects they name, its imported PDFs, its build inputs and its Project record (without the personal review kind) both ways, writing each Library only through its ordinary source functions with an internal link device. Nothing else crosses: review cards, comments, likes, overlays, agent notes, devices, logins and built PDFs stay in each Library, and no request with one Library's token ever reads the other Library. Without a link the service reads only the (empty) `project_links` table of each Library.
- **Build sandbox.** Every Library, the default one included, compiles in a sandbox (`thoughts_server.build_sandbox`). All Libraries are compiled by the same Unix account, so without a sandbox a LaTeX document could read any file that account can (TeX opens absolute paths) or run code: latexmk executes a project's `latexmkrc`, and code can reach the database socket. latexmk therefore runs in bubblewrap with:
  - no network, no `/proc`, its own process-ID namespace, no environment variables except TeX's own, and `-norc`;
  - read-only access to the TeX installation and the server's own code;
  - read-write access to the Library's own document folder only.

  This applies to builds, proposal previews, folder imports and HTML editions. If `bwrap` is missing, a build fails; it never falls back to compiling without the sandbox.
  - `THOUGHTS_SANDBOX_BUILDS=false` in `server.env` turns the sandbox off for the default Library only. Do this only on a server whose single user is its operator: every document and every agent proposal then compiles with the server account's full access. Other Libraries are always sandboxed.
  - latexmk gets `-norc` with or without the sandbox, so a `latexmkrc` in a document folder, in the account's home or in `/etc` is never read.
  - Inside the sandbox TeX cannot run programs at all (`shell_escape=f`), so a document that relies on restricted shell escape, for example on-the-fly EPS conversion, must ship the converted figure.
- **No credentials for other Libraries.** Their worker processes receive no restic credentials, and no `OPENAI_API_KEY` if an older `server.env` still sets one (the server itself no longer uses it: it runs no agents, and review cards re-anchor deterministically in every Library).
- **Sandbox tests.** `tests/test_build_sandbox.py` compiles a hostile document in the sandbox: an absolute `\input` of an outside file, a `latexmkrc`, and `\write18`. It runs wherever bubblewrap works (Fedora; the builder's kernel refuses user namespaces). `pytest --sandbox-builds` runs every compile test sandboxed.
- **Default folder segment.** Every Library must use the same default-folder segment (`default`). The API refuses to start if any Library differs. New Libraries are created with `default`.

## Add a Library

From a staged checkout of the deployed server version (for example `~/thoughts-server-<sha>`):

```bash
sudo ./deploy/fedora/create-library.sh sam                        # report: what it would do
sudo ./deploy/fedora/create-library.sh sam --apply --login sam    # do it, with an invite for the login sam
```

The script does the following:
- refuses unless the installed server has Library support (and, with `--login`, invites) and production is healthy;
- creates the database and folders;
- adds the registry entry and `THOUGHTS_LIBRARIES_FILE` to `server.env` (with a `.bak` copy);
- migrates the schema and records the `default` folder segment;
- restarts the API and the workers, which means a few seconds of downtime for everyone;
- with `--login USERNAME`: gives the login an invite (creating the login) and writes the invite link to `/root/thoughts-library-<name>-invite.txt` (root only);
- without `--login`: creates the devices `<name>-windows`, `<name>-windows-source-sync` and `<name>-android`, whose tokens go to `/root/thoughts-library-<name>-devices.json` (root only).

The script never prints the link or the tokens. Running it again completes a partial run and keeps existing data and devices; with `--login` it makes a new invite, which replaces the earlier one.

There is no DNS, Caddy or relay change.

## Hand the person their invite link

The link is the only thing the person needs: they open it, choose their own password, and sign in. No password and no token is ever sent to them.

```bash
sudo cat /root/thoughts-library-sam-invite.txt
```

Send it through an end-to-end encrypted channel, such as a Signal disappearing message. The link works once, for 7 days; a stolen and used link shows as a failed sign-in for the person, who then asks for a new one. Its page (`/app/connect.html`) offers:

- **Open in Thoughts**: the desktop or phone app opens its sign-in with the server and username filled in and asks for a new password (twice);
- **Use in the browser**: the web app at `/app/` asks for the new password;
- **Get Thoughts**: the desktop releases, for a person who has no app yet.

The password then signs in every app and the browser; each app gets its own device tokens. A new link for the same person (a forgotten password, an expired link):

```bash
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin --library sam invite sam'
```

or `POST /v1/apps/invites` from any of the Library's apps. The old password keeps working until the new link is used. Once the person has signed in, delete the file: `sudo shred -u /root/thoughts-library-sam-invite.txt`. The person sees and signs out their devices in the apps (`GET /v1/apps/devices`).

The same, without a shell: Thoughts Web's admin page (`/app/admin.html`, protocol/server-admin.md) lists every Library with its numbers, sets a login's password, makes a new sign-in link, adds, rotates and revokes device tokens, and makes a new person's Library. It needs the admin token (`sudo /srv/thoughts/venv/bin/thoughts-admin admin-token --env-file /etc/thoughts/server.env`, then `sudo systemctl restart thoughts-api`).

## Hand the person their tokens (fallback)

For apps that cannot sign in with a username yet (older releases), create the Library without `--login` and hand out device tokens. Print one token at a time:

```bash
sudo python3 -c 'import json; print(json.load(open("/root/thoughts-library-sam-devices.json"))["devices"]["sam-windows"])'
```

Send it through an end-to-end encrypted channel that expires, such as a Vaultwarden Send with a password and a one-day expiry, or a Signal disappearing message.

- **Windows**: install Thoughts from the `windows-*` GitHub release, then:

  ```powershell
  $ctl = "$env:LOCALAPPDATA\Programs\Thoughts\bin\thoughtsctl.exe"
  & $ctl set-server https://thoughts.example.org
  Read-Host 'Desktop token (sam-windows)' | & $ctl store-secret --account thoughts-windows
  Read-Host 'Publisher token (sam-windows-source-sync)' | & $ctl store-secret --account thoughts-source-sync
  ```

  Skip the guide's "export the source folders" step: the Library starts empty.
- **Android**: Settings › Server: address `https://thoughts.example.org`, token `sam-android`.

Once the person has stored the tokens, delete the file: `sudo shred -u /root/thoughts-library-sam-devices.json`.

## Administer a Library

Every `thoughts-admin` command takes `--library <name>`. It runs with that Library's environment, as if it were the only Library:

```bash
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin --library sam create-device sam-laptop'
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin --library sam rotate-device sam-android'
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin list-libraries'
```

- **Workers.** `THOUGHTS_LIBRARY=<name>` does the same for a worker entry point.
- **Backups.** `backup.sh` dumps every Library's database (`thoughts-lib-<name>-<stamp>.dump`) and adds each Library's `objects` and `worktree` to restic.
- **Disable a Library** without deleting it: set `"enabled": false` in the registry, then restart the API and the workers.

## Share a Project between two Libraries

The owner keeps the Project; the member gets a live copy next to their own Projects (protocol/project-links.md). Both edit text, decide proposals and, since 26 Nov 2026, change the Project's structure (documents, folders, imports, names); the member removing the copy leaves the share and removes nothing of the owner's, and only the owner shares it. Both Libraries must compile in the sandbox: a link is refused while the default Library runs with `THOUGHTS_SANDBOX_BUILDS=false`.

```bash
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin share-project "Shared math" --owner-library default --with sam'
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin audit-project-link "Shared math" --owner-library default --with sam'
sudo runuser -u thoughts -- bash -c 'set -a; . /etc/thoughts/server.env; set +a
  /srv/thoughts/venv/bin/thoughts-admin unshare-project "Shared math" --owner-library default --with sam --reason revoke'
```

- `share-project` finds the member's Library by the login's username, refuses on any name collision in it (it lists them), copies the Project and activates the link; it prints a JSON report. Running it again completes an interrupted copy.
- The API's link service copies later changes within about a second, in both directions. It runs only in the API process; workers and the CLI never copy.
- `audit-project-link` is read-only and exits 1 when a copy is corrupt, was changed outside the server, or differs from its worktree.
- `unshare-project` ends the link (`revoke` by the owner, `leave` by the member); the member keeps a frozen copy that is an ordinary Project of their Library from then on. A member who removes the copy from a device leaves the same way (`leave`), without a copy.
- `GET /v1/project-links` lists a Library's links for its own devices.

## Not covered yet

- **Default-Library paths.** The source-history timer and `integrity-check.sh` read production's `/srv/thoughts` paths directly and serve the default Library only.
- **App-link fallback page.** `/open/document/<id>` has no token, so its web fallback page looks only in the default Library. On a phone, the app opens such links itself.
- **Removing a Library.** There is no script yet. To remove one by hand:
  1. disable it in the registry;
  2. restart the API and the workers;
  3. `pg_dump` its database, then drop it;
  4. move its folder away.

## Test

`deploy/fedora/library-test/run.sh` runs the whole flow in a disposable Fedora 44 container with PostgreSQL 18. It installs a fake production server from this checkout, then:
- checks that a report-only run changes nothing;
- creates a Library and checks that each token sees only its own projects and objects;
- checks one worker child per Library;
- reruns the script and restarts the API;
- checks that a device created at runtime is routed;
- checks the backups.

`run.sh --project-links` then shares a Project between two Libraries on PostgreSQL (`library-test/project_links.py`, protocol/project-links.md): it creates the Library `sam` with `--login sam`, migrates both Libraries from 0038 through `0039_project_links`, makes a Project with a LaTeX source folder through the API, shares it with `thoughts-admin share-project`, and checks, with the API's own link service, edits in both directions (latencies printed), proposal decisions, mirrored conflicts closed from either side, from both and by a discard, the member's structural changes reaching the owner and the refusals that remain, a third Library and the member's own Project left alone, `GET /v1/project-links`, `audit-project-link` before and after tampering, an API restart, `unshare-project`, the owner removing a shared Project and the member leaving one by removing it.

bubblewrap cannot run in that container (Docker's seccomp profile refuses new namespaces, and the builder's kernel restricts unprivileged user namespaces), so the scenario builds with the development renderer (`THOUGHTS_RENDERER_BACKEND=development`, which compiles nothing) and every Library stays `THOUGHTS_SANDBOX_BUILDS=true`. Sandboxed builds of a shared Project are checked only on Fedora.

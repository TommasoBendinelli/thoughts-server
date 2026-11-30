<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Shared Projects between Libraries (project links)

Status: phase 1, server only (`project_links_v1`, branch feature/project-links, 23 November 2026; the member's rights widened on 26 November 2026, §3; comments shared since 27 November 2026, `project_link_comments_v1`, §15, and the document comments made with Comment… too, `project_link_feedback_comments_v1`, §15.5; shared with several people at once since 29 November 2026, `project_sharing_many_v1`, §16). No client changes: the Mac, the phone, the web app and the Library connector see a shared Project as an ordinary Project of their own Library, and a copied comment as an ordinary comment that names who made it (`shared_author`).

People who each have their own Library on the same server co-edit one Project. The Project stays in the **owner's** Library A, which is its authoritative home. Each **member's** Library B holds a live **replica** of it, listed next to the member's own Projects. A server-side **link** per member copies changes both ways within about a second; the owner's Library is the hub through which one member's change reaches the others (§16).

The key words MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119.

## 1. Model

- A link joins one Project of Library A (the owner) to the same Project in Library B (the member). Each link has two people, the owner and one member. Since 29 November 2026 a Project has one live link per person it is shared with, at most `MEMBER_LIMIT` (20) of them, each with its own replica Library (§16); before, it had at most one. A replica cannot itself be shared (no chains).
- The replica has the same Project ID, the same source paths (`docs-<folder>/…`, `.thoughts/projects/<sha256(id)>/default/…`), the same document IDs and the same PDF filenames as the original. Nothing is renamed, so the path mapping is the identity.
- Each Library keeps its own revisions. A's revisions are the authority; B's replica behaves towards A like a client device: it has a **base** per path (the last version of A it took in), it publishes its own changes against that base, and it takes in A's versions when it has nothing unpublished. The Project record and each imported PDF have a base too (§2, §12).
- Every Library keeps its own database, object store and worktree (`deploy/fedora/LIBRARIES.md`). The link service is the one documented crossing: it reads both databases and writes each one through the same functions a client upload goes through.
- The link service runs inside the API process that serves every Library (`thoughts_server.multi_library`). A single-Library server has no link service and no links.

## 2. What crosses, and what does not

Crosses (allowlist; anything else stays in its Library):

| item | direction | how |
|---|---|---|
| Managed sources (`source_files`) under every folder the owner's manifest declares, the manifest itself included | both | source writes (§4) |
| The objects those sources name: the source bytes, the HTML pages listed in `docs-<f>/tex/support/thoughts_html_attachments.txt` | both | copied by SHA-256, verified, before the source that names them is written |
| Agent proposals (`\agentProposedEdit`, Markdown proposal blocks) | both | inside the sources; decisions travel as decision claims (§6) |
| The `library_project` record, except `review_kind` | both | compared with its base (the record both last had): one side's change is copied, what both changed is merged field by field (a field one side changed takes that side's value; lists both changed keep what either added and drop what either removed; anything else both changed keeps A's value). No base yet (a link made before 26 Nov 2026): A's record is copied, as before. B's removed record never crosses (§9.2) |
| Imported PDFs of the Project (`format: pdf`, `rendering.sha256`): object, `publications` row, `document_identities` row | both | the object before the configuration that declares it, then copied and materialized as the desktop's Import document does. For a PDF A's configuration declares, compared with its base: the Library that lacks it gets it, unless it had it before, in which case it removed it from its Library and the other Library removes it too (as `POST /v1/library/removals` does: its cards and comments go, its object stays). Different bytes under one filename: A's are copied |
| Build-input snapshots (figures, generated inputs) of the Project's folders | both | the newest snapshot of a target is copied when the other side has none as new |
| Document identities of the Project's source documents | both | registered by the manifest when it is installed in the other Library |
| Comment threads of the Project's documents (`logical_comment` roots and their replies, those made before the Project was shared included) and the objects they name (the PDF a comment was made on, its HTML edition, its review version) | both | compared with their base, one row per comment; the objects first (§15) |
| Document comments of the Project's documents made with Comment… (`document_feedback` of kind `other`, those made before the Project was shared included) and the objects they name (the PDF snapshot, the HTML attachment page, pictures, review version) | both | compared with their base, one row per record; the objects first (§15.5) |

A record change copied into a Library means there what it meant where it was made: documents the change retired (`retired_filenames`) lose their review cards and comments in that Library too, and a source document it removed (`removed_identities`) that the Library's configuration no longer declares keeps no source path, so that declaring its source again reuses its identity (since 26 Nov 2026, in both directions; before, only the cards and comments of retired filenames went, and only in B).

Does not cross (each Library keeps its own):

- review cards and review records, review drafts (before steps), review kinds (`review_kind` of the record and of cards);
- likes and dislikes (document and card feedback), questions, drawings and text boxes (document feedback of kind `question`, `drawing`, `text`), reading overlays, notes (standalone comments), comments on documents of other Projects;
- agent notes, agent conversations, Copy for agent requests;
- built PDFs, HTML editions and reading publications: each Library builds its own PDFs (§8);
- display names, archive state and other per-Library PDF metadata;
- devices, logins, tokens, push registrations;
- source history before the link: the member sees the current state, not A's earlier revisions.

Links from the shared Project to the owner's PDFs that are not part of the Project are left as they are: in B they are inactive, as links to a PDF the Library does not have.

## 3. Authority and rights

26 Nov 2026: the owner widened the member's rights ("if we could let him do everything no? the history remains and we can always go back"; "removing means that we are no longer sharing"). Since then the member may do to the replica everything the owner may do to the Project, and it reaches the owner's Library the way the owner's changes reach the member's. Before, the member could only edit text, decide proposals, add and delete non-document files, publish, unpublish and reorder documents, add HTML pages and keep a review kind; every other change was refused with `project_link_owner_only`.

| action | owner (A) | member (B) |
|---|---|---|
| edit text of any source of the Project; add, edit or delete any file, a document's source included | yes | yes |
| add or change a folder's HTML pages (`POST /v1/html-pages`, `import_html`) | yes | yes |
| accept, reject or partially accept proposals; agents propose and withdraw | yes | yes |
| publish/unpublish a document (`set_document_published`, the `included` flag), reorder documents (`order`) | yes | yes |
| rename the Project, rename or remove a document, add, rename or remove folders (`add_source_folder`, `rename_source`, `remove_source`) | yes | yes |
| add documents: `include_source`, `import` of a PDF, `import_html`, `import_folder`, `POST /v1/library/url-imports` | yes | yes |
| move documents or folders within the Project (their sources and the configuration, as a client writes them) | yes | yes |
| move a document or folder of another Project into this one (`move_document`, `move_source_document`, `move_source`) | yes | yes, from the member's own Projects |
| move a document or folder of this Project to another Project | yes | **refused** |
| change the Project configuration's structure (a client's `thoughts-project.json` write) | yes | yes |
| delete the Project configuration file as a source | yes | **refused** |
| remove an imported PDF of the Project from the Library (`POST /v1/library/removals`) | yes | yes |
| remove the Project | yes: the link ends, the member keeps a frozen copy (9.2) | yes: the member **leaves** the share (9.2); nothing is removed from the owner's Library |
| set the Project's review kind (`set_review_kind`) | yes, own Library only | yes, own Library only |
| share the Project or invite someone (14) | yes, several people per Project (§16; one other person before 29 Nov 2026) | **refused** (`project_link_exists`) |

How each change crosses: sources and the configuration as any source (§4, conflicts §5, an edit wins over a deletion); the Project record and imported PDFs as §2 says; a folder the member adds is linked with the configuration that declares it (§11). Each Library keeps its own revision of the record, so a device of either side Syncs before its next Project change once the other side's change has arrived, as after a change from another of its own devices.

A refused member action changes nothing and is answered `409` with `error_code: "project_link_owner_only"` and a `detail` that names the owner:

- moving a document or folder of the replica to another Project (`move_document`, `move_source_document`, its plan `plan_move_source_document`, `move_source`, `POST /v1/library/projects` with the replica as `project_id`): the link would copy it to the owner as a removal from their Project. The member moves within the Project, or removes it;
- deleting the replica's configuration as a source (`POST /v1/sources/apply`, `POST /v1/source-publications`, a conflict resolution that deletes it): the Project is removed with the Library-project action, which for the member leaves the share.

The link never deletes a Project configuration in either Library: a configuration that disappears in A is the owner removing the Project, in B the member leaving it (9.2).

Writes of the link's own device are never refused. In A nothing is refused.

## 4. Forwarding

### 4.1 Per-path state

The owner's database keeps one row per path of the link (`project_link_paths`): the base (`base_sha256`, whether the path existed), A's revision of that base, B's revision when the base was taken, and the conflicts the path waits for (§5).

For each path the service compares A's current version `a`, B's current version `b` and the base, exactly as a client compares its local copy with the server (`protocol/sync_rules.json`, `source_rules`):

| condition | action |
|---|---|
| `a == b` | acknowledge: the base becomes `a` |
| `b == base` | install `a` in B (create, update or delete) |
| `a == base` | publish `b` to A against the base |
| otherwise (both changed, or no base) | publish `b` to A against the base: A merges with today's rules (`git merge-file`, `adjacent_edits`, `proposal_merge`, the manifest's three-way merge) or records a conflict |

After a publication to A, A's result is installed in B unless it is `b` itself. A deletion that cannot be applied because the other side changed the file meanwhile gives way: an edit wins over a deletion.

### 4.2 Writing

- Every write goes through the ordinary source functions (`publish_sources`, `apply_source`, `resolve_conflict`) of the receiving Library, with that Library's locks, merge rules, proposal reconciliation, comment reconciliation and materialization. Installs into B are batched into one publication per pass when they apply cleanly, and fall back to one write per path otherwise.
- Each Library has one internal, disabled device per link: `thoughts-project-link-<link id prefix>`, named after the other person. It writes what comes from the other Library.
- Operation IDs, publication IDs and decision IDs are UUIDv5 values derived from the link, the path, the direction and the exact versions involved (both Libraries' revisions and hashes). A retry after a crash reuses the same identities, so the receiving Library answers `duplicate`; nothing is written twice.
- Every forwarded operation carries provenance in `operations.provenance`: `project-link:` followed by JSON with `link_id`, the origin `library`, its `username`, the origin `device_id` and `operation_id` of the version that was copied.
- Objects are copied by SHA-256 into the receiving object store and verified before any row names them.

### 4.3 No echo

The state is compared, not replayed: what the link writes into one Library makes both sides equal, and equal paths are only acknowledged. A change is therefore copied once, whichever Library it starts in, and a write of the link device is never copied back.

### 4.4 Timing

The service wakes when a source write of the API process has committed and reads a small change marker of each linked Library (highest operation sequence, open conflicts, Project records, snapshots, publications, link rows) every 0.25 s, so writes of other processes (build worker, proposal resolutions) are seen too. Every link is also compared in full every 30 s, and new links are picked up within 2 s. A change is copied within about a second.

The service runs in the API process only (one process on Fedora). Should two processes ever run it, the deterministic identities make the second copy of a write answer `duplicate` or fail once and be compared again; nothing is written twice.

## 5. Conflicts

- A clash found while publishing B's version to A is an ordinary `SourceConflict` in A (current = A's version, incoming = B's). The service mirrors it into B as a `SourceConflict` of B with the sides swapped (current = B's version, incoming = A's version, the same base, a merged text with the usual markers), recorded by the link device's operation like any conflict answer. Both people see it in `GET /v1/conflicts` and can resolve or discard it.
- When one of the two is closed (resolved, discarded, or closed by the server's re-check of stale conflicts), the closing Library's current text of the path resolves the other one (`resolve_conflict`, with decision claims for the proposals it decided). A discard keeps the discarding side's text, so it wins in both Libraries.
- If the other side changed the file again since the conflict, the resolution merges onto that change as any resolution does. Should that merge clash, the new conflict belongs to that Library alone; the path waits until it is closed there, then continues from the resolution.
- If both are closed independently, the base becomes A's version at the time of the conflict and the two resolutions are merged like any concurrent edits.
- A path with an open conflict is not forwarded; other paths are.

## 6. Proposals

Proposals are text in the sources and cross with them. A decision travels as a decision claim (`protocol/agent-proposals.md` §10.4.2) on the forwarded write: for every proposal whose wrapper is in the base and absent from the forwarded text, the origin Library's `proposal` row says how it was decided (`accepted` → `accept`, `rejected` → `reject`, `decided_in_parts` → `partial`, `withdrawn` → `withdraw`, claim `origin: "project_link"`). A wrapper that vanished without a decision in the origin Library carries no claim and is `removed_outside` in the other one as well (in strict mode). Server-side resolutions (`/v2/agent-proposal-resolutions`) in either Library are decisions like any other: the resolved text and the claim are forwarded.

## 7. Markers without records

A review-card marker (`\ReviewCardMaskStart{…}`/`\ReviewCardMaskEnd{…}`, `<!-- thoughts:v1:start/end review:… -->`) or a comment marker (`\CommentAnchor`, …) in a shared source whose card or comment has no record in a Library MUST be kept byte for byte there, MUST NOT be shown and MUST NOT count as a removal. Review cards never cross, so the other person's card markers stay without a record. Since 27 November 2026 comments cross (§15): a comment marker gets its record in the other Library with the comment, usually in the same comparison as the source that carries it; until then, and for a comment that is not compared (§15.1), it is a marker without a record. The server already behaves so, and the tests check it:

- placements, re-anchoring, comment reconciliation and retention start from the Library's own records; a marker without a record is never read as a card or a comment;
- builds compile the markers to nothing (`review_instrumentation`), so they do not change the PDF;
- merges treat the other person's markers as text. As for one's own markers, an edit on the line next to a marker is not combined with an edit on the other side (`adjacent_edits`) and becomes a conflict: acceptable.

If one person's edit deletes the passage the other person's card marks, the card loses its markers in its own Library and is re-anchored or shown as needing attention there, as after any edit.
When the whole passage is gone from that Library's sources, Thoughts retires the card there and restores it when the passage comes back (`review-card-retire.md` §9). That check reads only the Library's own cards and sources.

## 8. Builds

Each Library builds its own PDFs, with its own review cards. After it has written into a Library, the service asks that Library for a render check (`conditional_render_check` of `all`, at most every 2 s per Library), as a client does after Sync; builds of the same state coalesce as usual. It is best effort: a check refused because the Library's build inputs changed while it ran is made again at once; any other failure is logged and the next client Sync builds.

## 9. Link, unlink, revoke

### 9.1 Share

```bash
thoughts-admin share-project <project id or name> --owner-library <a> --with <username>
```

- The member's Library is found by the username, as the router finds it for a sign-in (`multi_library.login_libraries`): a username held by no Library, by several, or by the owner's own Library is refused (`project_link_unknown_member`).
- Refused when either Library compiles without the sandbox (`project_link_sandbox_off`): the other person's LaTeX would run with the server account's full access. That is the default Library started with `THOUGHTS_SANDBOX_BUILDS=false`. The service also suspends a link while either Library is unsandboxed.
- Refused on any collision in B (`project_link_collision`, `collisions` lists them): a Project with the same ID or name, a live source or a file on disk under one of the Project's folders, a PDF filename or a document identity of the Project already in B, a PDF of B whose filename the Project record retired (it would be hidden in B).
- Refused when the Project is already shared with this person or is itself a replica (`project_link_exists`; for the first, `member_username` and `link_id` name the live link), when it is shared with `MEMBER_LIMIT` people already (`project_link_limit`, §16), and for an unknown Project or Library (`project_link_unknown_project`, `project_link_unknown_library`). A Project is named by its ID or by its name when that is unique. Sharing with another person while the Project is shared is not refused (since 29 Nov 2026): it makes that person's link beside the others.
- Otherwise it creates the link rows (`project_links`, in both databases, the same link ID), the two link devices, copies everything of §2 into B (seeding: every source in one or more publications), and activates the link. Running it again after a failure completes the seeding.

### 9.2 Unshare (revoke or leave)

```bash
thoughts-admin unshare-project <project> --owner-library <a> --with <username> [--reason revoke|leave]
```

The link ends: A's row becomes `ended`, B's `frozen`. B keeps its copy as an ordinary Project of its own Library: it no longer receives A's changes, its writes no longer go to A, and the member may change it in every way. Open mirrored conflicts stay as ordinary conflicts of each Library. Changes not yet copied stay where they were made. If the owner removes the Project, the link ends the same way (`end_reason: "owner_removed_project"`).

**Leaving by removal** (26 Nov 2026). When the member removes the replica (`POST /v1/library/projects` with `action: "remove"` from a device of B), the member leaves the share: in the same transaction as the removal, B's row becomes `frozen` with `end_reason: "leave"`, and the Project leaves B's Library as any removed Project does (its review cards and comments go, its sources stay in B's database, unlisted). The link service then ends A's row (`ended`, `end_reason: "leave"`). Nothing of the removal is copied: A's Project, its sources, record, PDFs and history stay as they are. A comparison that read B's row before the removal and B's sources after it still copies nothing of it, since B's removed record and configuration never cross (§2, §3).

### 9.4 Sharing again with the same person

A share to the Library whose copy of the Project is frozen by an ended link of the same Project (9.2) does not count
that copy as a collision: the ended link becomes live again (same link ID, both rows back to `seeding`, then `active`,
`ended_at` and `end_reason` cleared, `folders` the Project's folders now) and Syncs from the versions both last had.
What either side changed meanwhile is copied as any change is, and what both changed becomes a conflict (§5). This is
what 14.2 and 14.4 do when the owner shares again with someone who already had the Project.

When the member had left by removing the copy (9.2), what B still holds of it takes A's state: B's record is restored
from A's, every path's base becomes B's version (so A's versions are installed in B, B's leftovers deleted where A
has none), and nothing of B's leftovers goes to A.

### 9.5 Build inputs across a link

The newest build-input list of a target (§2) is copied to the other Library only when it names every path of that
Library's newest list for the target: a list that leaves an input out stays where it was made (`build_inputs_held` in
the link report). A device that has not downloaded a Project's inputs yet sends lists without them (24 Nov 2026: a
computer signed in for the first time sent an empty list for each of 42 PDFs, and the other Library's PDFs stopped
building). An input that is no longer used only stays in the other Library's list, which does not change a build.
Migration `0041_restore_build_inputs` made the last complete list current again where a list made on or after
24 Nov 2026 was empty.

Within one Library the same holds for every device (`POST /v1/build-input-snapshots`,
`build_inputs.register_device_build_inputs`): the device's list becomes the newest, except that inputs of the newest
list it leaves out while a source of the Project still names them (a `.md`, `.tex`, `.bib`, … whose text contains the
file's name, or its stem of four or more characters) are added back, and that fuller list becomes the newest. The
device gets its own list back. An input no source names any more is left out, as the device asked; a list sent again
that equals an older one becomes the newest too.

HTML pages of the target's own folder (role `asset`, a `.html`/`.htm` path under its `tex/` or `markdown/`) are added
back only when the PDF's last build links them or carries every page (its `html_pages` record; builds before
27 Nov 2026, which carried every page whatever they linked, protect none), and a list that leaves one out is still
copied to the other Library: the device decides which pages a PDF carries (the pages it links; every page for the
folder's alphabetically first PDF). Adding pages back because another note names them made the newest list differ
from the Mac's on every Sync, and the Mac sent every list again (30 Nov 2026).

### 9.3 Listing

`GET /v1/project-links` lists the calling Library's links: `link_id`, `project_id`, `role`, `status`, the other person's `peer_username`, `created_at`, `ended_at`, `end_reason`, `last_synced_at`, `last_error`, `blocked_folders`, `open_conflicts`.

## 10. Audit

```bash
thoughts-admin audit-project-link <project> --owner-library <a> --with <username>
```

Read-only. For every path of the link it reports `in_sync`, `pending` (one side changed since the base and is waiting to be copied) or `conflict`, and lists as **problems** (exit status 1):

- `corrupt_object`: an object's bytes do not hash to its name;
- `unexplained_version` (in B; a warning in A, whose older history may predate operation results): the current version of a path was produced by no operation of that Library;
- `worktree_differs`: the materialized file differs from the canonical source;
- `missing_object`: an imported PDF, an HTML page or a source object is missing in a Library that names it.

`comments` reports the link's comments (§15): `compared`, `in_sync`, `pending` (`comment_id` and `changed`: `owner`, `member` or `both`, the side that changed since the base, or the only side that has the comment) and `retired_with_document` (not compared). Pending comments are no problem.

## 11. Failure handling

- A write the receiving Library refuses (an invalid manifest, an identity collision introduced later, a path the folder's `.ThoughtIgnore` excludes) is recorded on the path (`last_error`) and on the link, and retried when either side changes again. Other paths continue.
- A folder the owner adds later that collides in B (B has sources there, or another Project of B declares it) is blocked (`blocked_folders`); while a folder is blocked, the manifest is not copied in either direction (B keeps the one before the folder), so B's catalogue stays valid, and imported PDFs wait too. The folder is taken in as soon as the collision is gone (B's sources there deleted, or the owner removes the folder again).
- A folder the member adds (B's configuration declares it, A's does not, and it was never linked) is linked at once: B's configuration and the folder's files go to A in the same comparison. If another Project of A declares the folder, it is blocked the same way, so A's catalogue stays valid, until the member removes it from the Project again. Sources A has there that no Project declares (a folder removed from the Project earlier leaves them) are compared as any path is: what differs is published against no base (a conflict when both have other text).
- A folder either person removes from the Project stops being linked; both keep their copies of it.
- Two databases cannot commit together. Each step commits in one Library, then the state in A; a crash between them is repaired by the next comparison (§4.3, deterministic identities).
- If the service is down, nothing is lost: both Libraries keep working, and the next comparison copies everything that changed.

## 12. Storage

Migration `0039_project_links` adds, in every Library's database:

- `project_links`: `id`, `project_id`, `role` (`owner`/`member`), `status` (`seeding`, `active`, `ended`, `frozen`), `owner_library_id`, `member_library_id`, `owner_username`, `member_username`, `device_id` (this Library's link device), `folders` (accepted folders, JSON), `blocked_folders` (JSON), `last_error`, `created_at`, `updated_at`, `last_synced_at`, `ended_at`, `end_reason`;
- `project_link_paths` (used in the owner's database): `link_id`, `path`, `base_sha256`, `base_present`, `owner_revision`, `member_revision`, `owner_conflict_id`, `member_conflict_id`, `pending_base_sha256`, `pending_base_present`, `pending_owner_revision`, `last_error`, `updated_at`. Since 26 Nov 2026 two kinds of rows are no source path (no source path starts with `thoughts-link:`): `thoughts-link:library_project`, whose `base_sha256` names the Project record's shared fields both Libraries last had (canonical JSON, an object of the owner's store), and `thoughts-link:pdf/<filename>`, whose base says that both had that imported PDF (`base_sha256` its object). Since 27 Nov 2026 also `thoughts-link:comment/<comment id>`, whose `base_sha256` names the comment as both Libraries last had it, without the fields each Library keeps for itself (canonical JSON in the owner's store, §15.2), and `thoughts-link:feedback/<feedback id>`, the same for a document comment (§15.5). No migration: the rows use the existing columns.

The tables are new and read by nothing older, so the migration may run while the previous version still serves.

## 13. Not in phase 1

- Client changes (a "Shared with …" label, the owner's name on refusals in the apps, `shared_author` next to a comment's author).
- Likes and dislikes, card feedback, overlays, notes or review cards shared between the people (comments are shared since 27 Nov 2026, §15).
- Push notifications for the other person's comments.
- Sharing the history of the Project before the link.

## 14. Sharing from the apps

Capability `project_sharing_v1` (`project_sharing.py`): the owner shares from a device of their Library, and a person
without an account is invited. A server that serves one Library has no sharing service: the routes answer
`404 sharing_unavailable` and `/v1/health` does not list the capability.

### 14.1 Listing

`GET /v1/project-shares?project_id=<ID or name>` (a device of the owner's Library): `{project_id, name,
shared_with_you_by, shares: [{link_id, username, status, created_at, last_synced_at, last_error}], invitations:
[{invitation_id, email, status, created_at, expires_at}], spare_libraries, people: [{username, email}]}`.
`shared_with_you_by` is the owner's username when the Project is a replica in this Library (it cannot be shared
again), and `also_shared_with` then lists the other people the owner shares it with (§16; empty otherwise);
`shares` lists every person the Project is shared with and `invitations` every pending invitation (§16);
`spare_libraries` counts the prepared Libraries an invited person can take (14.4). `people` are those this
Library shared a Project with before or who joined from its invitations (with the address they were invited at),
newest first, whose account still exists and who do not have this Project now: the apps offer them as one-tap
shares (14.2 with their username).

### 14.2 Share or invite

`POST /v1/project-shares` with `{project_id, username}` shares as 9.1 does, with the same refusals (`404
project_link_unknown_member` for a username no other Library holds; `409 project_link_exists`, `…_collision`,
`…_sandbox_off`). Answer: `{state: "shared", link_id, project_id, name, username}`.

With `{project_id, email}` instead it makes an invitation and answers it once: `{state: "invited", invitation,
invite_url, email: {to, subject, body}, spare_libraries}`. When the address accepted an earlier invitation of this
Library and that account still exists, no invitation is made: the Project is shared with that account at once (9.1,
9.4), answered as a share by username plus `invited_email` (no `email`: there is nothing to send). The server sends no email: the app opens the owner's email
app with `to`, `subject` and `body`, and the owner sends it. `invite_url` is `<public base>/app/join.html#<secret>`; the
server keeps only the secret's SHA-256. An invitation lasts 14 days and is used once; a new invitation of the same
Project to the same address withdraws the older one. Invitations to other addresses wait side by side, while the
Project is shared too (§16; before 29 Nov 2026 a second one was refused with `invitation_pending`), up to
`MEMBER_LIMIT` people shared with and invited together (`409 project_link_limit`). `422 invalid_email`.

### 14.3 Stop

`DELETE /v1/project-shares/{link_id}`: 9.2 with reason `revoke` (`{state: "stopped", …}`; `404
project_link_not_found`). `DELETE /v1/project-invitations/{invitation_id}` withdraws a pending invitation.

### 14.4 Accepting an invitation

The join page reads the secret from its fragment and sends it only in request bodies, to two routes that need no
device token (body at most 4 KB, address lock-out as for a sign-in; an unknown secret counts as a failed sign-in):

- `POST /v1/project-invitations/lookup {token}`: `{state: pending|accepted|cancelled|expired, project_name, inviter,
  expires_at, accepted_username}`; `404 invitation_not_found`.
- `POST /v1/project-invitations/accept {token, username, password}`: the username must be free on the whole server
  (`409 username_taken`), the password a valid one (`422 invalid_password`). The person gets a Library of their own,
  then the Project is shared with it (9.1). Answer: `{state: "joined", username, project_name, inviter, shared,
  share_error}`; the page then offers the Thoughts app and the web app, where the person signs in with the new password.
  `409 invitation_used`, `410 invitation_expired`.
- `POST /v1/project-invitations/accept {token, existing: true, username, password}`: for someone who already has an
  account ("I already have a Thoughts account" on the page). The username and password are checked as a sign-in is
  (same lock-outs, per address and per username; an unknown username and a wrong password get the same `401
  sign_in_failed`), then the Project is shared with that account's Library (9.1, 9.4); no Library is made or taken.
  Answer as above plus `existing_account: true`. `409 own_project` for the inviter's own account.

Where the Library comes from:

1. A prepared spare, if one is free: a registry Library whose ID starts with `spare-`
   (`deploy/fedora/create-library.sh spare-N --apply --spare`) with no login yet. The server takes it by writing its
   one `library_claims` row and the person's login in one transaction.
2. Otherwise the server makes one itself (`account_libraries.py`), with no administrator and no restart: the schema
   `lib_acct_<12 hex>` in the accounts database its own account owns (`THOUGHTS_ACCOUNTS_DATABASE_URL`, created once by
   `install-native.sh`; no right to create databases is needed), reached with `search_path` set to it; a folder
   `<registry folder>/acct-<12 hex>`; `alembic upgrade head`; the `default` folder segment; an entry in the server's own
   registry (`THOUGHTS_ACCOUNT_LIBRARIES_FILE`, read with the admin's). The API serves it at once; every process that
   did not make it (another API process, the worker services, which run one child per Library) notices the changed
   registry within seconds and serves it too. Backups dump the accounts database once.
3. With neither (a server without `THOUGHTS_ACCOUNT_LIBRARIES_FILE` and no free spare): `503 no_spare_library`, and
   the invitation stays usable. `spare_libraries` (14.1) is then the number of free spares; a server that makes
   Libraries answers `1000`.

## 15. Comments

Capability `project_link_comments_v1` (27 November 2026; the owner: "comments across users are not shared!!!"). Phase 1
kept comment threads in each Library. Since then the threads of a shared Project's documents cross both ways, the ones
made before the Project was shared (or before the server was updated, on links already active) included. Owner
defaults: either person may reply, edit, toggle `needs_action`, delete and restore any comment of the Project; the later
change wins; after the link ends both keep their comments, frozen like the sources (9.2); no push notification announces
the other person's comment yet.

### 15.1 Which comments

A thread is the link's when its root, in either Library, is a document comment (not a note: `subtype` `Note` or scope
`standalone`) made on a document of the Project: its `origin.document_id` is a document or folder either Library's
configuration of the Project declares, else `origin.collection` + `.pdf` is one of the Project's PDF filenames, else its
`scope.source_file` is in a linked folder. Replies follow their root (`thread_root_id`). Comment IDs, document IDs, PDF
filenames and paths are the same in both Libraries.

Not compared:

- a thread whose document leaves the Project: its row goes, each Library keeps what it has, and it is compared afresh
  should the document come back (as an imported PDF's row, §2);
- a comment that either Library retired with its document (`deletion_reason: document_deleted`): each Library retires
  and restores those itself, as the document's removal crosses (§2: retired filenames, removed identities, PDFs). When
  the Project is shared again after the member left by removing the copy (9.2, 9.4), the comments that removal retired
  in B take A's state again (restored where A has them).

### 15.2 Comparison

Each comment is compared as the Project record is (§2), against its base: the comment both Libraries last had, kept as
canonical JSON in A's object store and named by the row `thoughts-link:comment/<comment id>` (§12). What is compared is
the record without:

- the fields each server sets: `revision`, `content_updated_at`, `linking`, `source_removal`, `pdf_placement`,
  `shared_author` (15.4) and the evidence of a deletion (`deletion_reason`, `document_deletion`, `source_deletion`);
- the fields each Library keeps for itself once it has the comment: `scope` and `source_authority` (each Library links
  the comment to its own sources), `created_at`, and the stamps `updated_at` and `origin_id`, which a copied change
  takes from the side it was made on;
- `contents`, for a root whose text a source marker holds (`source_authority: "client-v1"` in either Library): the
  marker (`\CommentAnchor{id}{text}`) crosses with the source, and each Library reads the text from its own source.

| condition | action |
|---|---|
| both equal | acknowledge: the base becomes it |
| only one side changed since the base | copied to the other side |
| both changed | merged field by field: a field one side changed takes that side's value, a field both changed the later change (`content_updated_at`, else `updated_at`; the owner's on a tie) |
| only one Library has it | copied to the other, a deleted comment (tombstone) too |
| both have it and there is no base (compared afresh) | the later change is taken whole; a different `origin.document_id` is a collision: recorded on the row (`last_error`), nothing copied |

A deletion and an edit made meanwhile therefore give a deleted comment that keeps the edited text, which either person
can restore. A reply made while the other person deleted its thread arrives deleted, since its thread is deleted in
the Library it is copied into.

### 15.3 Writing

- A comment is written into the receiving Library as an operation of the Library's link device (`apply_operation`),
  against its revision there, with provenance `project-link:` followed by JSON with `link_id`, the origin `library`,
  its `username`, the `device_id` and `operation_id` of the comment's last write there, and `comment_id`. The operation
  ID is derived from the link, the Library, the comment, its revision there and the value written, so a retry answers
  as the first write did. Roots are written before replies, a reply after the reply it answers.
- First the objects the comment names are copied, verified by SHA-256, as far as the other Library has them: the PDF it
  was made on (`origin.pdf_sha256`), its HTML edition (`origin.html_edition_sha256` and the edition's files) and its
  review version (`review_version`). Object retention keeps them while the comment exists, as for any comment.
- A new copy takes `scope` and `source_authority` from the other Library; the receiving Library checks them against
  its own sources (`canonical_source_comment`), so a marker comment is `source_linked` there once the source with its
  marker has arrived (sources are compared first, in the same pass). Afterwards each Library derives its own scope,
  except that a PDF-only copy takes the other side's `source_linked` scope (the marker the other Library inserted
  reaches this one with the source).
- The write is projected to the comment's PDF placement as an app's write is, but never queues an annotation anchor
  job: only the Library where a comment was made inserts its marker, which then crosses as a source edit. A copy
  (one with `shared_author`) is not anchored even when an app of the receiving Library edits it.
- A root the link deletes tombstones its replies in that Library, as an app's deletion does.
- The link may change a comment's `origin` (a document moved or renamed in the other Library), as a document move does.
- States are compared, not replayed (§4.3): what the link writes makes both sides equal, and a comment written by a
  link device is never copied back.

### 15.4 Who made a copy

The copy carries `shared_author: {"username": …}`, the username of the person in whose Library the comment was made
(the link's `owner_username` or `member_username`; a copy the link copies on keeps the name it has, so a comment
one member made reaches the other members through the owner's Library naming that member, §16); the original
carries none. The field is server-set: only the link
sets it, when it makes the copy; every other write keeps the record's value, and an app's value is ignored (an app that
sends it back or leaves it out changes nothing, and its retry stays a duplicate). It appears wherever the comment does:
`/v1/changes`, `/v1/projections`, and the comment's PDF placement (`annotation`). An app shows it next to `author`;
older apps ignore it.

### 15.5 Document comments (Comment…)

Capability `project_link_feedback_comments_v1` (27 November 2026; the owner: the person a Project is shared with did not
see comments made with the selection menu's Comment…). Those comments are not logical comments but document feedback
records (`document-feedback.md`, collection `document-feedback`) of kind `other` (§9 there: `polarity: "neutral"`,
`kind: "other"`, `resolved_at` closes them). Since then they cross both ways with the semantics of §15, the ones made
before the Project was shared (or before the server was updated) included: either person may edit, resolve, reopen,
delete and restore one; the later change wins; after the link ends both keep their copies.

**Which records.** A record is on the Project when its document (`anchor.pdf.document_id`) is a document or folder either
Library's configuration declares (as in 15.1). Of those the link shares the ones whose `kind` is `other` in either
Library (`SHARED_FEEDBACK_KINDS`), and keeps sharing a record it shares already (it has a row) whatever its kind becomes,
so a comment changed into a question stays one record in both Libraries. Likes and dislikes (no `kind`), questions,
drawings and text boxes are never shared; review card feedback (`review_card_feedback`) is not either. A record whose
document leaves the Project loses its row, as a comment does (15.1). Removing a document keeps its feedback
(`document-feedback.md` 3), so there is nothing retired with a document to leave out.

**Comparison.** As 15.2, with the row `thoughts-link:feedback/<feedback id>`. What is compared is the record without the
fields each Library keeps for itself: `revision` (each Library counts its own), `shared_author` (15.4), the fields the
first write fixes (`anchor`, `view`, `created_at`, `created_origin_id`, `document-feedback.md` 3), which a new copy takes
from the other Library, the stamps `updated_at` and `origin_id`, which a copied change takes from the side it was
made on, and `starred` (`document-feedback.md` 14), which stays with the person who gave it: a new copy has none. `review_version`, `pictures`, `comment`, `resolved_at`, `deleted`/`deleted_at` and unknown fields are compared
and copied. When both changed, the fields are merged as in 15.2 (the later change by `updated_at`), with `polarity` and
`kind` taken together and `deleted` and `deleted_at` taken together; a merged record that would not pass the API's
validation (a like with `resolved_at`, say) is replaced by the later side's whole record. Both have it without a base: the
later change is taken; on different documents it is a collision, recorded on the row.

**Writing.** As 15.3: an operation of the receiving Library's link device with provenance `project-link:` and JSON with
`link_id`, `library`, `username`, `device_id`, `operation_id` and `feedback_id`, a deterministic operation ID, after the
objects the record names are copied, verified by SHA-256, as far as the other Library has them: the PDF snapshot
(`anchor.pdf.pdf_sha256`), the HTML attachment page (`anchor.html_attachment.sha256`), every picture
(`pictures[].object_sha256`, `document-feedback.md` 12) and the review version (`review_version`). They are the objects
retention keeps for the record, so the receiving Library keeps and serves them (`GET /v1/objects/{sha256}`). The write
carries the record's next revision in that Library, so it wins there as an app's next edit would, and passes the
validation of an app's document feedback write. It asks for no build (feedback has no render impact).

**Who made a copy.** As 15.4: the copy carries `shared_author: {"username": …}`, the original none. Apps send back the
whole record they have, so a document feedback write may carry `shared_author` with any value, or leave it out: it is
accepted and ignored, the record keeps its own value (none on a record of the Library's own), and the operation keeps
the submission so its retry stays a duplicate. It appears in `/v1/changes`, `/v1/projections` and `/v1/document-sync`.
An app shows "by <username>" for a record with `shared_author`; older apps ignore it.

**Audit.** `audit-project-link` reports them as `document_comments` (`compared`, `in_sync`, `pending` with
`feedback_id` and `changed`).

## 16. Several people

Capability `project_sharing_many_v1` (29 November 2026; the owner: "I need to share this project with multiple people.
Right now it's just one person, it doesn't make sense."). Since then the owner shares one Project with several people
at once: each person has a link of their own (9.1) and a replica in their own Library. Nothing else changed: each
link is the two-Library link of §1–15, compared on its own.

### 16.1 The owner's Library is the hub

- A change the owner makes reaches every member: each link copies it (4.1).
- A change a member makes reaches the owner's Library through that member's link; from there every other link copies
  it on, as a change of the owner's Library. The members' Libraries never meet. The link service compares every link
  whose Libraries changed in each round (4.4), so a member's change reaches the other members in one or two rounds,
  usually within about a second.
- The same holds for everything §2 lists: the Project record, imported PDFs, build-input lists (§9.5 per link),
  comments and document comments (§15). A comment one member made reaches another member naming that member
  (`shared_author`, 15.4), not the owner.
- Provenance (4.2) names the link that wrote and the Library it copied from: a member's change copied on by another
  link names the owner's Library and its username.

### 16.2 Concurrent changes of two members

- Two members change different parts of one file: the first to arrive is published to the owner's Library, the second
  is merged there against its own link's base (4.1), and the merged text goes to everyone.
- Two members change the same lines: the second publication clashes in the owner's Library; the conflict is the
  owner's (5) and is mirrored to the member whose change clashed. Closing it from either of them gives everyone the
  resolution; the other member sees no conflict, only the result.
- One member deletes a file another member changed: the deletion reaches the owner's Library first or second; either
  way the edit wins over the deletion (4.1) and comes back to everyone.

### 16.3 Per person

- Stopping a share (14.3, `unshare-project --with`) ends that person's link only; they keep a frozen copy (9.2), the
  others keep following. A member who leaves by removing their copy (9.2) ends their own link only.
- Sharing again with the same person resumes their ended link (9.4); the same person twice is refused
  (`project_link_exists`, naming them).
- The owner removing the Project ends every link (`owner_removed_project`); each member keeps a frozen copy.
- `GET /v1/project-links` lists one owner row per person in the owner's Library; a member's Library lists its own link
  only. `GET /v1/project-shares` lists every person and pending invitation (14.1) and, for a member,
  `also_shared_with`.
- `audit-project-link --with <username>` audits one person's link.
- At most `MEMBER_LIMIT` (20) people per Project, shared with and invited together: every link compares the whole
  Project after each change of the owner's Library.
- No migration: `project_links` never had a unique Project column; the owner's database simply holds one owner row per
  person.


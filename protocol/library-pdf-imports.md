<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# A PDF that cannot be read is refused for good

`POST /v1/library/imports` opens the uploaded PDF before it makes it a Library PDF. A PDF that cannot be
read (a download that stopped part way still starts with `%PDF-`) or that has no pages is refused:

```
422 {"detail": "Imported PDF is invalid: <reason>", "error_code": "imported_pdf_invalid"}
```

The Library-project change `import` (`POST /v1/library/projects`) answers the same 422 for a Library PDF
that cannot be read (one imported before this check). Before 29 November 2026 that refusal was a 409,
which elsewhere on this route means "the Project changed on another device; Sync and try again".

A client takes the change out of its queue on this answer, removes its local copy of the import, tells
the person which PDF was not imported, and goes on with the changes queued after it. Those carry base
revisions that counted the dropped change, so each queued change of the same Project, and each move
into it, is moved one revision back. Retrying the same bytes can never succeed.

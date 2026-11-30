<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Links to Library PDFs and their anchors

A note links a Library PDF (an imported PDF some Project selects) by its Library filename
without `.pdf`, the *key*, and an *anchor*, the place in that PDF the link opens:

| Source | Form |
|---|---|
| LaTeX | `\PdfLink{key}{anchor}{text}`; the old `\CrossPdfLink{docs-<folder>/key}{anchor}{text}` resolves the same way |
| Markdown | `[text](key.pdf#anchor)` (no fragment: `document-start`); the old `[text](../../docs-<folder>/key.pdf#anchor)` too |

The build finds the PDF by its filename in any Project (the linking note's own Project first)
and writes the link as a `GoToR` action to the PDF's filename with the explicit destination
`[page /XYZ left top null]` (page 0-based, PDF points from the bottom left of the page). Readers
of the PDF (Mac, phone, web) only follow that destination; nothing about anchors is resolved on a
device. (An HTML edition's `thoughts-link:pdf` passes the anchor name instead, `docs/html-edition.md`;
the Mac's HTML view opens it as a named destination of the target PDF, which works for named
destinations, not for doc-anchors or a `page.N` the PDF does not name itself.)
A link that cannot be resolved stays visible text without an action, and the build reports it
in its warnings (`\PdfLink{key}{anchor} stays inactive: …`); every other link and document
still builds.

## Links to notes

A note links another note with `\SourceLink{path}{label}{text}` (same folder) or
`\CrossSourceLink{docs-<folder>/path}{label}{text}`, where `label` is a `\SourceLabel{label}` the
target defines; Markdown writes a relative link, with `#source-label:label` or no fragment. Since
19 Nov 2026 the label `document-start` opens the target's start in LaTeX too, as for `\PdfLink`,
so a note without labels can still be linked. A web link to the server's Open in Thoughts page
(`<server>/open/document/<id>`) is not a Thoughts link: proposal checks refuse a new one
(thoughts-cli 1.13.1, reason `server_page_link`) and suggest the Thoughts link.

## Anchors

Capability `pdf_link_named_destinations_v1` (in `/v1/health` and `/v1/ready`): a server
without it knows only `document-start` and doc-anchor names.

An anchor is resolved in this order (`renderer_tools/doc_links.resolve_pdf_anchor`):

1. `document-start`: the top left of the first page's crop box.
2. A **doc-anchor**: a non-link annotation of the PDF whose contents are `doc-anchor:<name>`
   (Create PDF Link Anchor… on the Mac). Exactly one annotation may have the name; two or more
   leave the link inactive. The link opens 12 pt above and left of the annotation. A doc-anchor
   wins over a named destination with the same name.
3. `page.N` (N ≥ 1): the top left of the N-th page of the file, as `read_document` numbers
   pages, for every PDF. It is the file's page even where the PDF's own `page.N` destination
   (hyperref's, which follows printed page numbers) is elsewhere. N past the last page leaves
   the link inactive ("it has K page(s), page.1 to page.K").
4. A **named destination** of the PDF, by its exact name. LaTeX papers made with hyperref,
   most arXiv papers among them, have them: `equation.1`, `figure.caption.13`, `figure.3`,
   `table.caption.2`, `section.2`, `subsection.2.1`, `section*.10` (an unnumbered heading or
   run-in paragraph), `appendix.A`, `subsection.A.1`, `cite.<bibtex key>`, `Doc-Start`,
   `theorem.1`, `Item.3`, `Hfootnote.2`. The link opens the point the destination names:
   `/XYZ left top`, `/FitH` and `/FitBH` top, `/FitV` and `/FitBV` left, `/FitR` left and top,
   `/Fit` and `/FitB` the page's top left. A null or missing coordinate is the crop box's left
   or top edge; every point is kept inside the crop box.

Anything else leaves the link inactive; the warning lists the PDF's closest anchor names.

Anchor names consist of letters, digits, `.`, `:`, `*`, `_` and `-`, starting with a letter or
digit (`^[A-Za-z0-9][A-Za-z0-9_.:*-]*$`). None of `:` and `*` is special inside the build's
`\PdfLink` (which `\detokenize`s its arguments), a URI or a Markdown link fragment, so
`\PdfLink{key}{section*.10}{text}` and `[text](key.pdf#section*.10)` are written as is. A named
destination with any other character (a space, `#`, `%`, `/`, braces…) cannot be linked; link
its page with `page.N` or ask for a doc-anchor. Keys keep the stricter rule
`^[A-Za-z0-9][A-Za-z0-9_.-]*$`.

## Listing a PDF's anchors

`GET /v1/pdf-anchors?pdf_sha256=<sha256>` (or `filename=<Library filename>`, `.pdf` optional,
or `document_id=<id>`: exactly one), optional `citations=true`. Any device token.

```json
{
  "schema_version": 1,
  "listing_version": 1,
  "pdf_sha256": "…",
  "filename": "Paper_e8927e3eab6b.pdf",
  "document_id": "…",
  "page_count": 18,
  "anchors": {
    "doc_anchors": [{"name": "main-result", "page": 7, "label": "Theorem 2. …"}],
    "equations":   [{"name": "equation.1", "page": 3, "label": "(1) EVALUATE(mi,Q) = …"}],
    "figures":     [{"name": "figure.caption.13", "page": 9, "label": "Figure 3: …"}],
    "tables":      [{"name": "table.caption.5", "page": 7, "label": "Table 1: …"}],
    "sections":    [{"name": "subsection.2.1", "page": 3, "label": "2.1 Evaluation is …"}],
    "appendices":  [{"name": "appendix.A", "page": 15, "label": "A Item Characteristic Curves"}],
    "other":       [{"name": "Doc-Start", "page": 1, "label": "…"}]
  },
  "citation_count": 54,
  "pages": {"count": 18, "names": "page.1 to page.18"},
  "unlinkable_destinations": [],
  "labels_complete": true
}
```

- `filename` and `document_id` are present when the PDF was named by them (the Library's
  current PDF of that name or document).
- Groups by hyperref's names: `equations` (`equation.*`, `AMS.*`), `figures` (`figure.*`,
  `subfigure.*`), `tables` (`table.*`, `subtable.*`), `sections` (`part`, `chapter`,
  `section`, `subsection`, … with or without `*`), `appendices` (`appendix.*` and section names
  numbered with a capital letter, `subsection.A.1`), `citations` (`cite.*`, only with
  `citations=true`; `citation_count` always), `other` (everything else). Each group is in
  reading order. Left out: hyperref's `page.N` (rule 3 above), a destination a doc-anchor of
  the same name replaces (that doc-anchor has `"replaces_destination": true`), and names that
  cannot be anchors or whose page is not in the PDF (`unlinkable_destinations`).
- `label`: up to 60 characters of the text at the place: for an equation its printed number
  and line (`(1) …`), for a figure or table the start of its caption, for a heading the
  heading, for a citation the start of the reference. Labels come from the PDF's text layer
  and can be garbled (math, ligatures) or empty (a scanned page); they are hints for choosing
  an anchor, not part of it. `labels_complete` is false when label extraction stopped at its
  time limit (a very long PDF); the names and pages are complete regardless.
- A doc-anchor a link cannot use carries `problem` (two annotations with its name, a name with
  other characters, unusable geometry).
- The listing depends only on the PDF's bytes: the server computes it once per SHA-256 and
  keeps it (`<state_root>/pdf-anchors/`).

Errors: `404 pdf_not_found` (no such PDF or object), `422 invalid_pdf_anchor_request` (not
exactly one of the three names, or a malformed SHA-256), `422 not_a_pdf`,
`422 pdf_unreadable`; each JSON body has `detail` and `error_code`.

## Agents

Agents link an equation, figure, table or section of a Library PDF without asking anyone to make
an anchor: they call the `pdf_anchors` tool (the claude.ai connector, the Mac's Thoughts MCP
server), which reads this listing, and write the name it lists, e.g.
`\PdfLink{Paper_e8927e3eab6b}{equation.1}{Eq.~(1)}`. thoughts-cli (proposals and new notes
written by the connector) refuses a link whose anchor the PDF does not have (`invalid_link`,
reason `pdf_anchor_not_found`, the closest names in the message, the best one as
`links[].suggestion`) when the server has this capability.

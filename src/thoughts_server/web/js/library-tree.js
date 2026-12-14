// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The Library list as the desktop app shows it (shell/commentsoverview.cpp): Projects by name, and in
// each Project the documents built from sources, then imported PDFs, then unpublished documents, then
// the web pages of its folders. Each group is in alphabetical order of the names its rows show, as
// people read them: case-insensitive, "page 2" before "page 10".
//
// Plain functions of the loaded data, no DOM: the Library page renders their result, and the tests
// run them in Node.

const collator = new Intl.Collator(undefined, { sensitivity: "accent", numeric: true });

export function compareNames(a, b) {
  return collator.compare(String(a ?? ""), String(b ?? ""));
}

/** An imported PDF, as the desktop tells it: marked imported, or its id or source is a PDF. */
export function isImported(doc) {
  return doc?.imported === true || /\.pdf$/i.test(doc?.id || "") || /\.pdf$/i.test(doc?.source_file || "");
}

// The 12 hex digits the Mac adds to an imported file's name to keep it unique ("…_db3d665398be.pdf").
const IMPORT_SUFFIX = / (?=[0-9a-f]*\d)[0-9a-f]{12}$/i;

/**
 * The name a row shows. A name that is a file name (no spaces, words joined by "_", as an import
 * names a PDF after its file) is read as words: "EMO__Pretraining_Mixture_of_Experts_9d2e3ade57bf"
 * is "EMO: Pretraining Mixture of Experts". Other names are kept as written.
 */
export function readableTitle(name, filename = "") {
  const text = String(name || "").trim() || String(filename || "").replace(/\.pdf$/i, "");
  if (/\s/.test(text) || !text.includes("_")) return text;
  let words = text.replace(/_-_/g, " - ").replace(/__+/g, ": ").replace(/_/g, " ").replace(/\s+/g, " ").trim();
  // The import suffix goes when a title of two words or more is left.
  const stripped = words.replace(IMPORT_SUFFIX, "");
  if (stripped !== words && /\S\s+\S/.test(stripped)) words = stripped;
  return words.replace(/^: |: $/g, "") || text;
}

/** Approved review cards per PDF filename. */
export function cardCounts(cards) {
  const counts = new Map();
  for (const card of cards || []) {
    if (card?.status !== "approved") continue;
    const stem = card.primary?.pdf_stem;
    if (stem) counts.set(stem + ".pdf", (counts.get(stem + ".pdf") || 0) + 1);
  }
  return counts;
}

function parseIso(value) {
  if (typeof value !== "string" || !value) return null;
  const time = Date.parse(value.replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(time) ? null : time;
}

/** The source folders of a Project: its connected docs-* folders and its default folder. */
export function projectFolders(project) {
  const folders = new Set();
  for (const folder of project?.project_configuration?.source_folders || []) if (folder?.path) folders.add(folder.path);
  for (const folder of project?.source_folders || []) if (folder?.project) folders.add(folder.project);
  return folders;
}

/** The title a web page row shows: its <title>, a live page's host, or its file name. */
export function pageTitle(page) {
  const title = String(page?.title || "").trim();
  if (title) return title;
  if (page?.live_url) {
    try { return new URL(page.live_url).host; } catch { /* the file name then */ }
  }
  return String(page?.path || "").split("/").pop().replace(/\.html$/i, "");
}

function documentItem(doc, { publications, counts, proposalCounts, unpublished }) {
  const pub = publications.get(doc.filename);
  const pages = pub?.metadata?.page_count || doc.page_count || 0;
  return {
    kind: "document",
    key: "doc:" + doc.filename,
    title: readableTitle(pub?.metadata?.display_name || doc.name, doc.filename),
    filename: doc.filename,
    imported: isImported(doc),
    unpublished,
    pages,
    cards: counts.get(doc.filename) || 0,
    // Pending agent proposals in the document's sources (web-proposals.md), when the server says.
    proposals: proposalCounts?.get(doc.filename) || 0,
    updated: parseIso(pub?.source_modified_at || pub?.published_at),
    archived: !!pub?.metadata?.archived,
    // An unpublished document's PDF has left the Library (the desktop does not open it either).
    missing: !pub && !unpublished,
    closed: !pub && unpublished,
  };
}

function pageItem(page) {
  return {
    kind: "page",
    key: "page:" + page.path,
    title: pageTitle(page),
    path: page.path,
    live: !!page.live_url,
    snapshot: !!page.snapshot_of,
    pages: 0,
    cards: 0,
    updated: null,
  };
}

const GROUPS = [
  ["sourced", "Documents"],
  ["imported", "Imported PDFs"],
  ["unpublished", "Unpublished"],
  ["pages", "Web pages"],
];

function grouped(items) {
  const byKey = new Map(GROUPS.map(([key]) => [key, []]));
  for (const item of items) {
    const key = item.kind === "page" ? "pages" : item.unpublished ? "unpublished" : item.imported ? "imported" : "sourced";
    byKey.get(key).push(item);
  }
  return GROUPS.map(([key, label]) => {
    const list = byKey.get(key);
    // Unpublished documents keep the desktop's order inside their group: sourced, then imported.
    list.sort((a, b) => (key === "unpublished" ? Number(a.imported) - Number(b.imported) : 0) || compareNames(a.title, b.title));
    return { key, label, items: list };
  }).filter((group) => group.items.length);
}

function summarize(id, name, items, extra = {}) {
  const published = items.filter((item) => item.kind === "document" && !item.unpublished);
  return {
    id, name, ...extra,
    groups: grouped(items),
    documents: items.filter((item) => item.kind === "document").length,
    pages: published.reduce((sum, item) => sum + (item.pages || 0), 0),
    cards: items.reduce((sum, item) => sum + (item.cards || 0), 0),
    proposals: items.reduce((sum, item) => sum + (item.proposals || 0), 0),
    updated: items.reduce((latest, item) => (item.updated != null && (latest == null || item.updated > latest) ? item.updated : latest), null),
  };
}

/**
 * The Library as rows: [{id, name, groups: [{key, label, items}], documents, pages, cards, proposals,
 * updated}] for each Project by name, then "Other PDFs" (PDFs no Project lists) when there are any.
 * `data` has projects, publications (Map filename -> entry), cards, pages (the folders' web pages)
 * and proposalCounts (Map filename -> pending agent proposals; optional).
 */
export function libraryTree(data) {
  const publications = data.publications || new Map();
  const counts = cardCounts(data.cards);
  const proposalCounts = data.proposalCounts || new Map();
  const pagesByFolder = new Map();
  for (const page of data.pages || []) {
    if (!page?.path || !page.folder) continue;
    if (!pagesByFolder.has(page.folder)) pagesByFolder.set(page.folder, []);
    pagesByFolder.get(page.folder).push(page);
  }
  const listed = new Set();
  const projects = [];
  for (const project of data.projects || []) {
    const seen = new Set();
    const items = [];
    for (const [docs, unpublished] of [[project.documents, false], [project.unpublished_documents, true]]) {
      for (const doc of docs || []) {
        if (!doc?.filename || seen.has(doc.filename)) continue;
        seen.add(doc.filename);
        listed.add(doc.filename);
        items.push(documentItem(doc, { publications, counts, proposalCounts, unpublished: unpublished || doc.published === false }));
      }
    }
    for (const folder of projectFolders(project)) for (const page of pagesByFolder.get(folder) || []) items.push(pageItem(page));
    projects.push(summarize(project.id, project.name || "Project", items, { projectCards: project.review_kind === "project" }));
  }
  projects.sort((a, b) => compareNames(a.name, b.name));
  const others = [...publications.values()].filter((pub) => pub?.filename && !listed.has(pub.filename))
    .map((pub) => documentItem({ filename: pub.filename, name: pub.metadata?.display_name, imported: true }, { publications, counts, proposalCounts, unpublished: false }));
  if (others.length) {
    const other = summarize("other-pdfs", projects.length ? "Other PDFs" : "PDFs", others, { other: true });
    // No Project: one list, without group names.
    other.groups = [{ key: "other", label: "", items: others.sort((a, b) => compareNames(a.title, b.title)) }];
    projects.push(other);
  }
  return projects;
}

// ---------- Search ----------

export function fold(text) {
  return String(text ?? "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
}

export function queryWords(query) {
  return fold(query).split(/\s+/).filter(Boolean);
}

/**
 * The rows that match a search: every word is in the row's title, its file, or its Project's name
 * ("concepts kl" finds "KL divergence" in concepts). A Project whose name has every word keeps all
 * its rows. Projects without a match are left out; [] for no words means no search.
 */
export function filterTree(tree, query) {
  const words = queryWords(query);
  if (!words.length) return tree;
  const found = [];
  for (const project of tree) {
    const name = fold(project.name);
    if (words.every((word) => name.includes(word))) { found.push({ ...project, nameMatch: true }); continue; }
    const groups = project.groups.map((group) => ({
      ...group,
      items: group.items.filter((item) => {
        const text = name + " " + fold(item.title) + " " + fold(item.filename || item.path || "");
        return words.every((word) => text.includes(word));
      }),
    })).filter((group) => group.items.length);
    if (groups.length) found.push({ ...project, groups });
  }
  return found;
}

/** [[text, matched]] pieces of `text`, where matched pieces are the query's words. */
export function highlight(text, query) {
  const value = String(text ?? "");
  const words = queryWords(query);
  if (!words.length || !value) return [[value, false]];
  // Folding can change lengths (ligatures); fall back to no highlight then.
  const folded = fold(value);
  if (folded.length !== value.length) return [[value, false]];
  const marks = new Array(value.length).fill(false);
  for (const word of words) {
    for (let at = folded.indexOf(word); at >= 0; at = folded.indexOf(word, at + 1)) {
      for (let i = at; i < at + word.length; i++) marks[i] = true;
    }
  }
  const pieces = [];
  for (let i = 0; i < value.length;) {
    let j = i;
    while (j < value.length && marks[j] === marks[i]) j++;
    pieces.push([value.slice(i, j), marks[i]]);
    i = j;
  }
  return pieces;
}

// ---------- Dates ----------

const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const day = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
const dayYear = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });

/** "14:05" today, "Yesterday", "27 Nov" this year, "27 Nov 2025" before. */
export function libraryDate(ms, now = Date.now()) {
  if (ms == null) return "";
  const date = new Date(ms);
  const today = new Date(now);
  const start = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  if (ms >= start) return time.format(date);
  if (ms >= start - 86400000) return "Yesterday";
  return (date.getFullYear() === today.getFullYear() ? day : dayYear).format(date);
}

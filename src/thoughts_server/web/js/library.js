// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The Library tab: the person's Projects and their documents, and a document viewer that draws every
// review card's answer areas on its pages (cards whose primary.pdf_sha256 is the shown PDF).
//
// The list looks and works like the desktop Library (30 Nov 2026): one compact row per Project, which
// opens to its documents and web pages in the desktop's groups and order (library-tree.js). Which
// Projects are open is remembered in this browser; a search opens every Project with a match.

import { describeError } from "./api.js";
import { clear, formatBytes, formatFull, h, stateView, store, toast } from "./dom.js";
import { libraryData } from "./library-data.js";
import { filterTree, highlight, libraryDate, libraryTree } from "./library-tree.js";
import { cardRegions } from "./review-fold.js";
import { PdfViewer, pdfBytes } from "./viewer.js";
import { attachFeedback } from "./feedback.js";
import { attachPdfDrawing } from "./pdf-draw.js";
import { desktopLinkButton } from "./desktop-link.js";
import { openPageLink, prefetchPages } from "./html-pages.js";
import { attachProposals } from "./proposals.js";

export function mount(container, route) {
  if (route.view === "doc") return mountDocument(container, route);
  return mountList(container);
}

// ---------- Projects and documents ----------

const OPEN_KEY = "thoughts.web.library.open_projects";
// While the app is open, coming back from a document finds the list as it was left.
let lastQuery = "";
let lastRow = null;

const SVG = "http://www.w3.org/2000/svg";
const ICONS = {
  chevron: "M6 3.5 10.5 8 6 12.5",
  folder: "M1.75 4.25c0-.83.67-1.5 1.5-1.5h3l1.5 1.5h5c.83 0 1.5.67 1.5 1.5v6c0 .83-.67 1.5-1.5 1.5h-9.5c-.83 0-1.5-.67-1.5-1.5z",
  source: "M4 1.75h5.25L12.5 5v9.25H4zM9.25 1.75V5h3.25M7.25 8.5 5.75 10l1.5 1.5M9.25 8.5l1.5 1.5-1.5 1.5",
  pdf: "M4 1.75h5.25L12.5 5v9.25H4zM9.25 1.75V5h3.25M6 8h4.5M6 10h4.5M6 12h3",
  page: "M8 1.75a6.25 6.25 0 1 0 0 12.5 6.25 6.25 0 1 0 0-12.5zM1.75 8h12.5M8 1.75c-1.9 1.7-1.9 10.8 0 12.5M8 1.75c1.9 1.7 1.9 10.8 0 12.5",
  live: "M8 6.5a1.5 1.5 0 1 0 0 3 1.5 1.5 0 1 0 0-3zM5.2 10.8a4 4 0 0 1 0-5.6M10.8 5.2a4 4 0 0 1 0 5.6M3.4 12.6a6.5 6.5 0 0 1 0-9.2M12.6 3.4a6.5 6.5 0 0 1 0 9.2",
  search: "M7 2.25a4.75 4.75 0 1 0 0 9.5 4.75 4.75 0 1 0 0-9.5zM10.5 10.5l3.75 3.75",
  reload: "M13.25 8A5.25 5.25 0 1 1 11.7 4.3M13.25 1.75v3.5h-3.5",
};

function icon(name, className = "") {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", "lib-icon " + className);
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

function marked(text, query) {
  return highlight(text, query).map(([piece, hit]) => (hit ? h("mark", { text: piece }) : piece));
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function mountList(container) {
  const remembered = store.getJson(OPEN_KEY, []);
  const open = new Set(Array.isArray(remembered) ? remembered : []);
  // During a search every Project with a match is open; closing one lasts until the search changes.
  let searchClosed = new Set();
  const search = h("input", {
    class: "input lib-search-input", type: "search", placeholder: "Search the Library", value: lastQuery,
    "aria-label": "Search the Library", autocomplete: "off", spellcheck: "false", enterkeyhint: "search",
  });
  const slash = h("kbd", { class: "lib-kbd", title: "Press / to search", "aria-hidden": "true" }, "/");
  const toggleAll = h("button", { class: "btn small", type: "button" }, "Expand all");
  const reload = h("button", { class: "btn small icon ghost", type: "button", title: "Load the Library again", "aria-label": "Load the Library again" }, icon("reload"));
  const summary = h("p", { class: "lib-summary small muted", "aria-live": "polite" });
  const body = h("div", { class: "lib-body" });
  clear(container).append(h("div", { class: "page lib-page" },
    h("div", { class: "lib-toolbar" },
      h("div", { class: "lib-title" }, h("h1", { text: "Library" }), summary),
      h("div", { class: "lib-tools" },
        h("label", { class: "lib-search" }, icon("search", "lib-search-icon"), search, slash),
        toggleAll, reload)),
    body));

  let alive = true;
  let tree = [];
  let shown = [];
  const searching = () => search.value.trim() !== "";
  const isOpen = (project) => (searching() ? !searchClosed.has(project.id) : open.has(project.id));
  const remember = () => store.setJson(OPEN_KEY, [...open]);

  const setOpen = (section, project, value) => {
    if (searching()) { if (value) searchClosed.delete(project.id); else searchClosed.add(project.id); }
    else { if (value) open.add(project.id); else open.delete(project.id); remember(); }
    section.querySelector(".lib-project-row").setAttribute("aria-expanded", String(value));
    section.querySelector(".lib-children").hidden = !value;
    section.classList.toggle("open", value);
    updateToggleAll();
  };

  const updateToggleAll = () => {
    const all = shown.length > 0 && shown.every(isOpen);
    toggleAll.textContent = all ? "Collapse all" : "Expand all";
    toggleAll.disabled = shown.length === 0;
  };

  const itemRow = (project, item, query) => {
    const meta = h("span", { class: "lib-meta" },
      h("span", { class: "lib-col lib-cards", title: item.cards ? plural(item.cards, "review card", "review cards") : null },
        item.cards ? plural(item.cards, "card", "cards") : ""),
      h("span", { class: "lib-col lib-pages" }, item.pages ? `${item.pages} p.` : ""),
      h("span", { class: "lib-col lib-date", title: item.updated ? formatFull(item.updated) : null }, libraryDate(item.updated)));
    const docHref = item.filename ? `#/library/doc?file=${encodeURIComponent(item.filename)}` : null;
    const flags = [
      // Pending agent proposals: the flag opens the document with its proposals beside it.
      item.proposals && !item.closed ? h("span", {
        class: "lib-flag proposals", role: "link", tabindex: "-1",
        title: `${plural(item.proposals, "pending agent proposal", "pending agent proposals")}: open them`,
        on: { click: (event) => { event.preventDefault(); event.stopPropagation(); lastRow = item.key; location.hash = docHref + "&proposals=1"; } },
      }, plural(item.proposals, "proposal", "proposals")) : null,
      item.live ? h("span", { class: "lib-flag" }, "Live") : null,
      item.archived ? h("span", { class: "lib-flag" }, "Archived") : null,
      item.missing ? h("span", { class: "lib-flag warn" }, "No PDF yet") : null,
    ];
    const iconName = item.kind === "page" ? (item.live ? "live" : "page") : item.imported ? "pdf" : "source";
    const label = h("span", { class: "lib-name" }, marked(item.title, query));
    const tip = [item.title, item.filename || item.path,
      item.closed ? "Unpublished: its PDF is not in the Library" : item.unpublished ? "Unpublished: its cards are not offered for review" : null,
    ].filter(Boolean).join("\n");
    const attrs = {
      class: "lib-row lib-item" + (item.unpublished ? " unpublished" : ""), title: tip,
      dataset: { key: item.key, project: project.id },
    };
    if (item.closed) {
      // Not opened, but still a stop for the arrow keys.
      return h("div", { ...attrs, class: attrs.class + " closed", tabindex: "0", "aria-disabled": "true" }, icon(iconName, "lib-kind"), label, flags, meta);
    }
    if (item.kind === "page") {
      return h("button", { ...attrs, type: "button", on: { click: () => { lastRow = item.key; openPageLink("thoughts-html:" + item.path); } } },
        icon(iconName, "lib-kind"), label, flags, meta);
    }
    return h("a", { ...attrs, href: docHref, on: { click: () => { lastRow = item.key; } } },
      icon(iconName, "lib-kind"), label, flags, meta);
  };

  const projectSection = (project, index, query) => {
    const expanded = isOpen(project);
    const childrenId = `lib-project-${index}`;
    const row = h("button", {
      class: "lib-row lib-project-row", type: "button", "aria-expanded": String(expanded), "aria-controls": childrenId,
      dataset: { key: "project:" + project.id, project: project.id },
    },
      icon("chevron", "lib-chevron"), icon("folder", "lib-folder"),
      h("span", { class: "lib-name" }, marked(project.name, project.nameMatch ? query : "")),
      h("span", { class: "lib-count", title: plural(project.documents, "document", "documents") }, String(project.documents)),
      project.projectCards ? h("span", { class: "lib-flag warn", title: "This Project's cards are project cards" }, "Project cards") : null,
      project.proposals ? h("span", { class: "lib-flag proposals", title: plural(project.proposals, "pending agent proposal", "pending agent proposals") },
        plural(project.proposals, "proposal", "proposals")) : null,
      h("span", { class: "lib-meta" },
        h("span", { class: "lib-col lib-cards", title: project.cards ? plural(project.cards, "review card", "review cards") : null },
          project.cards ? plural(project.cards, "card", "cards") : ""),
        h("span", { class: "lib-col lib-pages" }, project.pages ? `${project.pages} p.` : ""),
        h("span", { class: "lib-col lib-date", title: project.updated ? formatFull(project.updated) : null }, libraryDate(project.updated))));
    const children = h("div", { class: "lib-children", id: childrenId, role: "group", "aria-label": project.name, hidden: !expanded },
      project.groups.length ? project.groups.map((group) => [
        group.label ? h("div", { class: "lib-group" }, group.label, h("span", { class: "lib-group-count" }, String(group.items.length))) : null,
        group.items.map((item) => itemRow(project, item, query)),
      ]) : h("p", { class: "lib-empty small muted" }, "No documents yet."));
    const section = h("section", { class: "lib-project" + (expanded ? " open" : ""), dataset: { project: project.id } }, row, children);
    row.addEventListener("click", () => setOpen(section, project, !isOpen(project)));
    return section;
  };

  const draw = () => {
    if (!alive) return;
    const query = search.value.trim();
    lastQuery = search.value;
    tree = libraryTree(libraryData);
    shown = filterTree(tree, query);
    const documents = tree.reduce((sum, p) => sum + p.documents, 0);
    const projects = tree.filter((p) => !p.other).length;
    summary.textContent = query
      ? (shown.length ? `${plural(shown.reduce((n, p) => n + p.groups.reduce((m, g) => m + g.items.length, 0), 0), "match", "matches")} in ${plural(shown.length, "Project", "Projects")}` : "No matches")
      : `${plural(projects, "Project", "Projects")} · ${plural(documents, "document", "documents")}`;
    slash.hidden = !!search.value;
    if (!tree.length) {
      body.replaceChildren(stateView({ title: "The Library is empty", text: "PDFs you add on the Mac or the phone appear here." }));
    } else if (!shown.length) {
      body.replaceChildren(stateView({ title: "Nothing found", text: `No document or Project matches “${query}”.`,
        action: h("button", { class: "btn", type: "button", on: { click: () => { search.value = ""; searchClosed = new Set(); draw(); search.focus(); } } }, "Clear the search") }));
    } else {
      body.replaceChildren(h("div", {},
        libraryData.projectsError ? h("p", { class: "notice warn" }, "Projects are not available on this server; showing every PDF.") : null,
        h("div", { class: "lib-tree card" },
          h("div", { class: "lib-head", "aria-hidden": "true" },
            h("span", { class: "lib-name" }, "Name"),
            h("span", { class: "lib-meta" }, h("span", { class: "lib-col lib-cards" }, "Cards"),
              h("span", { class: "lib-col lib-pages" }, "Pages"), h("span", { class: "lib-col lib-date" }, "Updated"))),
          shown.map((project, index) => projectSection(project, index, query)))));
    }
    updateToggleAll();
  };

  // Back from a document: its row again, in view and focused.
  const restore = () => {
    const row = lastRow && body.querySelector(`[data-key="${CSS.escape(lastRow)}"]`);
    if (row && !row.closest(".lib-children")?.hidden) {
      row.scrollIntoView({ block: "center" });
      row.focus({ preventScroll: true });
    }
  };

  const load = (force) => {
    if (!libraryData.loaded) body.replaceChildren(stateView({ text: "Loading the Library…", loading: true }));
    libraryData.load({ force }).then(() => { draw(); restore(); }, (error) => {
      if (!alive) return;
      if (libraryData.loaded) { toast(describeError(error), "error"); draw(); return; }
      body.replaceChildren(stateView({ title: "The Library did not load", text: describeError(error), error: true,
        action: h("button", { class: "btn", on: { click: () => load(true) } }, "Try again") }));
    });
  };

  search.addEventListener("input", () => { searchClosed = new Set(); draw(); });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && search.value) { event.preventDefault(); search.value = ""; searchClosed = new Set(); draw(); }
    else if (event.key === "Escape") search.blur();
    else if (event.key === "ArrowDown" || event.key === "Enter") {
      const first = visibleRows()[0];
      if (first) { event.preventDefault(); first.focus(); }
    }
  });
  toggleAll.addEventListener("click", () => {
    const expand = !shown.every(isOpen);
    for (const project of shown) {
      const section = body.querySelector(`.lib-project[data-project="${CSS.escape(project.id)}"]`);
      if (section) setOpen(section, project, expand);
    }
  });
  reload.addEventListener("click", () => load(true));

  // Keys, as in a tree: ↑ ↓ move, → opens a Project or enters it, ← closes it or goes back to it,
  // Home and End; typing a letter searches. "/" searches from anywhere on the page.
  const visibleRows = () => [...body.querySelectorAll(".lib-row")].filter((row) => !row.closest(".lib-children")?.hidden);
  body.addEventListener("keydown", (event) => {
    const row = event.target.closest?.(".lib-row");
    if (!row || event.altKey || event.ctrlKey || event.metaKey) return;
    const rows = visibleRows();
    const at = rows.indexOf(row);
    const go = (target) => { if (target) { event.preventDefault(); target.focus(); target.scrollIntoView({ block: "nearest" }); } };
    const projectRow = row.classList.contains("lib-project-row");
    const section = row.closest(".lib-project");
    const project = shown.find((p) => p.id === section?.dataset.project);
    switch (event.key) {
      case "ArrowDown": go(rows[at + 1]); break;
      case "ArrowUp": at === 0 ? go(search) : go(rows[at - 1]); break;
      case "Home": go(rows[0]); break;
      case "End": go(rows[rows.length - 1]); break;
      case "ArrowRight":
        if (projectRow && project) {
          event.preventDefault();
          if (!isOpen(project)) setOpen(section, project, true);
          else go(section.querySelector(".lib-children .lib-row"));
        }
        break;
      case "ArrowLeft":
        if (projectRow && project && isOpen(project)) { event.preventDefault(); setOpen(section, project, false); }
        else if (!projectRow) go(section?.querySelector(".lib-project-row"));
        break;
      default:
        if (event.key.length === 1 && event.key !== " " && event.key !== "/") {
          search.focus();
          search.setSelectionRange(search.value.length, search.value.length);
        }
    }
  });
  const onSlash = (event) => {
    if (event.key !== "/" || event.altKey || event.ctrlKey || event.metaKey) return;
    const typing = event.target.closest?.("input, textarea, select, [contenteditable]");
    if (typing || document.querySelector("dialog[open], .html-page")) return;
    event.preventDefault();
    search.focus();
    search.select();
  };
  document.addEventListener("keydown", onSlash);

  load(false);
  return () => { alive = false; document.removeEventListener("keydown", onSlash); };
}

// ---------- One document ----------

function mountDocument(container, route) {
  const filename = route.query.get("file") || "";
  const wantedSha = (route.query.get("sha") || "").toLowerCase();
  const startPage = Number(route.query.get("page")) || 1;
  const focusCard = route.query.get("card");
  const title = h("div", { class: "doc-title ellipsis", text: filename.replace(/\.pdf$/i, "") });
  const pageInput = h("input", { class: "page-input", type: "number", min: 1, inputmode: "numeric", "aria-label": "Page", value: "1" });
  const pageCount = h("span", { text: "" });
  const pageNo = h("label", { class: "pageno" }, pageInput, pageCount);
  const showPage = (page) => {
    if (document.activeElement !== pageInput) pageInput.value = String(page);
    pageCount.textContent = ` / ${viewer?.numPages || ""}`;
    desktop.update();
  };
  pageInput.addEventListener("change", () => {
    const page = Math.round(Number(pageInput.value));
    if (viewer && page >= 1 && page <= viewer.numPages) viewer.scrollToPage(page, { behavior: "instant" });
    else if (viewer) pageInput.value = String(viewer.currentPage);
  });
  pageInput.addEventListener("keydown", (event) => { if (event.key === "Enter") pageInput.blur(); });
  const cardsToggle = h("button", { class: "btn small", type: "button", "aria-pressed": "true", hidden: true }, "Cards");
  const zoomOut = h("button", { class: "btn small icon zoom", type: "button", title: "Zoom out", "aria-label": "Zoom out" }, "−");
  const zoomIn = h("button", { class: "btn small icon zoom", type: "button", title: "Zoom in", "aria-label": "Zoom in" }, "+");
  const drawButton = h("button", { class: "btn small", type: "button", title: "Draw on the pages", hidden: true }, "Draw");
  const proposalsButton = h("button", {
    class: "btn small proposals-btn", type: "button", hidden: true, "aria-pressed": "false",
    title: "Pending agent proposals of this document: see and decide them",
  }, "Proposals");
  // The document at the page on screen in the Mac or Windows app, once its id and PDF are known.
  const desktop = desktopLinkButton({
    state: () => ({ documentId: current.documentId, pdfSha256: current.sha, page: viewer?.currentPage || startPage }),
  });
  const bar = h("div", { class: "viewer-bar" },
    h("a", { class: "btn small ghost", href: "#/library", title: "Back to the Library", "aria-label": "Back to the Library" }, "←"),
    title, pageNo, proposalsButton, drawButton, cardsToggle, zoomOut, zoomIn, desktop.element);
  const host = h("div", { class: "pdf-scroll" });
  const status = h("div");
  host.append(status);
  const shell = h("div", { class: "viewer-shell" }, bar, host);
  clear(container).append(shell);

  let viewer = null;
  let alive = true;
  let showCards = true;
  let detachFeedback = null;
  let ink = null;
  let proposals = null;
  let canDraw = false;
  const stickyOffset = () => {
    const top = document.querySelector(".topbar")?.getBoundingClientRect().height || 0;
    return top + bar.getBoundingClientRect().height;
  };

  const drawOverlays = (sha) => {
    if (!viewer) return;
    const overlays = [];
    const cards = libraryData.cards.filter((c) => c.status === "approved" && (c.primary?.pdf_sha256 || "").toLowerCase() === sha);
    if (showCards) {
      for (const card of cards) {
        const question = card.primary?.question || "Review card";
        const regions = card.primary?.scope === "document" ? [] : cardRegions(card);
        for (const region of regions) {
          overlays.push({
            page: region.page, rect: region.rect, kind: "area", title: question,
            className: card.card_id === focusCard ? "current" : "",
            onClick: (_overlay, el) => showCardPopover(card, el),
          });
        }
      }
    }
    overlays.push(...feedbackOverlays(sha));
    overlays.push(...(proposals?.overlays(sha) || []));
    viewer.setOverlays(overlays);
    cardsToggle.hidden = cards.length === 0;
    cardsToggle.textContent = `Cards (${cards.length})`;
    cardsToggle.setAttribute("aria-pressed", String(showCards));
  };

  const feedbackOverlays = (sha) => detachFeedback?.overlays(sha) || [];

  cardsToggle.addEventListener("click", () => { showCards = !showCards; drawOverlays(current.sha); });
  zoomIn.addEventListener("click", () => viewer?.setZoom(viewer.zoom * 1.2));
  zoomOut.addEventListener("click", () => viewer?.setZoom(viewer.zoom / 1.2));

  const current = { sha: "", documentId: null };
  (async () => {
    status.replaceChildren(stateView({ text: "Loading the document…", loading: true }));
    try {
      await libraryData.load();
    } catch (error) {
      if (!libraryData.loaded && !wantedSha) throw error;
    }
    if (!alive) return;
    const pub = libraryData.publications.get(filename);
    const sha = wantedSha || pub?.sha256?.toLowerCase();
    title.textContent = libraryData.displayName(filename);
    document.title = `${title.textContent} · Thoughts`;
    if (!sha) {
      status.replaceChildren(stateView({ title: "This PDF is not in the Library", text: filename, error: true,
        action: h("a", { class: "btn", href: "#/library" }, "Back to the Library") }));
      return;
    }
    current.sha = sha;
    current.documentId = pub?.document_id || libraryData.documentEntry(filename)?.document?.document_id || null;
    desktop.update();
    const progress = h("p", { class: "small muted" }, "Downloading…");
    status.replaceChildren(stateView({ text: "Downloading the PDF…", loading: true }), progress);
    const bytes = await pdfBytes(sha, (fraction, received) => {
      progress.textContent = fraction !== null ? `${Math.round(fraction * 100)} %` : formatBytes(received);
    });
    if (!alive) return;
    status.replaceChildren();
    if (pub?.project) prefetchPages(pub.project);
    viewer = new PdfViewer(host, {
      stickyOffset,
      onPageChange: (page) => showPage(page),
      onSelection: (selection) => { if (!ink?.active) detachFeedback?.onSelection(selection); },
      // thoughts-html: links: a folder's HTML pages (a live page opens its address in a new tab).
      onLink: (href) => openPageLink(href, { publication: pub }),
    });
    await viewer.open(bytes);
    if (!alive) { viewer.destroy(); return; }
    pageInput.max = String(viewer.numPages);
    showPage(Math.min(startPage, viewer.numPages));
    const documentId = current.documentId;
    detachFeedback = attachFeedback({
      viewer, filename, documentId, pdfSha256: sha,
      sourceBuilt: libraryData.sourceBuilt(filename),
      redraw: () => drawOverlays(sha),
    });
    drawOverlays(sha);
    // Drawing (document-feedback.md 10) with the tools of a web page's drawing.
    ink = attachPdfDrawing({
      viewer, header: bar, start: drawButton,
      canSave: () => canDraw,
      onStart: () => { closePopover(); detachFeedback?.stop(); },
      onSave: (drawings, comment) => detachFeedback.saveDrawings(drawings, comment),
    });
    detachFeedback.canDraw().then((ok) => { canDraw = ok; drawButton.hidden = !ok || !alive; });
    // Pending agent proposals beside the PDF (web-proposals.md), decided on the server.
    proposals = attachProposals({
      filename, shell, button: proposalsButton, pdfSha256: sha,
      getViewer: () => viewer,
      redraw: () => drawOverlays(sha),
      open: route.query.get("proposals") === "1",
      onCount: (count) => libraryData.setProposalCount(filename, count),
      rebuilt: {
        // The Library's current PDF of this document (another sha once a decision is rebuilt).
        check: async () => (await libraryData.refreshPublications()).get(filename)?.sha256?.toLowerCase() || null,
        // The rebuilt PDF, at the page on screen, with the proposals still open.
        show: (newSha) => {
          const page = viewer?.currentPage || 1;
          location.hash = `#/library/doc?file=${encodeURIComponent(filename)}&page=${page}&proposals=1&v=${newSha.slice(0, 12)}`;
        },
      },
    });
    let page = startPage;
    let fraction = 0;
    if (focusCard) {
      const card = libraryData.cards.find((c) => c.card_id === focusCard);
      const region = card ? cardRegions(card)[0] : null;
      if (region) { page = region.page; fraction = Math.max(0, region.rect[1] - 0.15); }
    }
    if (page > 1 || fraction > 0) requestAnimationFrame(() => viewer?.scrollToPage(page, { fraction, behavior: "instant" }));
  })().catch((error) => {
    if (!alive) return;
    status.replaceChildren(stateView({ title: "The document did not open", text: describeError(error), error: true,
      action: h("a", { class: "btn", href: "#/library" }, "Back to the Library") }));
  });

  const unsubscribe = libraryData.subscribe(() => { if (current.sha) drawOverlays(current.sha); });
  return () => {
    alive = false;
    unsubscribe();
    proposals?.dispose();
    ink?.dispose();
    desktop.dispose();
    detachFeedback?.destroy();
    viewer?.destroy();
    closePopover();
    document.title = "Thoughts";
  };
}

let popover = null;
function closePopover() { popover?.remove(); popover = null; }

function showCardPopover(card, anchor) {
  closePopover();
  const rect = anchor.getBoundingClientRect();
  const kind = card.review_kind === "project" ? "Project card" : null;
  popover = h("div", { class: "menu", role: "dialog", "aria-label": "Review card", style: { maxWidth: "340px" } },
    h("div", { class: "menu-head" },
      h("strong", { text: card.primary?.question || "Review card" }),
      kind ? h("span", { class: "chip warn", style: "margin-top:6px" }, kind) : null),
    h("a", { class: "btn small primary", style: "margin: 6px", href: `#/review/session?card=${encodeURIComponent(card.card_id)}` }, "Review this card"));
  document.body.append(popover);
  const width = popover.offsetWidth;
  popover.style.left = `${Math.max(16, Math.min(window.innerWidth - width - 16, rect.left))}px`;
  const below = rect.bottom + 8;
  popover.style.top = `${below + popover.offsetHeight > window.innerHeight ? Math.max(8, rect.top - popover.offsetHeight - 8) : below}px`;
  const away = (event) => {
    if (popover && !popover.contains(event.target)) { closePopover(); document.removeEventListener("pointerdown", away, true); }
  };
  setTimeout(() => document.addEventListener("pointerdown", away, true));
  window.addEventListener("scroll", closePopover, { once: true, passive: true });
}

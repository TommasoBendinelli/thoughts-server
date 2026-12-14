// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Agent edit proposals of a Library PDF (protocol/web-proposals.md): a panel beside the viewer lists
// the pending proposals of the document's sources with their explanation, the conversation that made
// them and their changed words (Inline, Side by side, LaTeX), and decides them: Accept or Reject one,
// Accept all or Reject all, Undo the last decision. While the panel is open the PDF marks where each
// proposal is (its changed words, as the Mac and the phone mark them).
//
// The browser has no copy of the sources, so the server applies each decision itself, exactly as it
// applies a phone's (agent-proposals.md 10.4.1): the source gets the section 7 output and the proposal
// is recorded as accepted or rejected for every device. A decision names the exact source version
// the list showed; when that source changed since (an edit on the Mac, another agent), the server
// refuses it (source_changed), nothing is written and the list loads again.

import { ApiError, NetworkError, capabilities, describeError, getJson, postJson } from "./api.js";
import { formatFull, formatWhen, h, openDialog, parseTime, store, uuid4 } from "./dom.js";

export const CAPABILITY = "web_proposal_decisions_v1";
const VIEW_KEY = "thoughts.web.proposals.view";
const VIEWS = [["inline", "Inline"], ["side", "Side by side"], ["latex", "LaTeX"]];
const FOLD_KEEP = 110; // characters of unchanged text kept on each side of a change
const WATCH_MS = 4000;
const WATCH_LIMIT_MS = 6 * 60000;

export async function proposalsAvailable() {
  return (await capabilities()).has(CAPABILITY);
}

/** {filename: pending count} of every Library PDF with pending proposals, or null without support. */
export async function fetchProposalCounts() {
  if (!(await proposalsAvailable())) return null;
  const body = await getJson("/v1/agent-proposals/summary");
  return new Map((body?.documents || []).map((d) => [d.filename, d.pending]));
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Sends a request that takes a device sequence. A sequence another tab or device took is retried with
 * the next one, and an answer lost on the network with the same sequence and operation (the server
 * answers a retried operation with what it did). Runs under the outbox's lock, so this tab's queued
 * answers and the decision do not race for a sequence.
 */
async function withSequence(send) {
  const run = async () => {
    let sequence = (await getJson("/v1/device-sequence")).next_device_sequence;
    for (let attempt = 0; ; attempt++) {
      try {
        return await send(sequence);
      } catch (error) {
        if (attempt < 5 && error instanceof ApiError && error.status === 409 && error.code === "device_sequence_assigned") {
          sequence = Number(error.body?.next_device_sequence) || sequence + 1;
          continue;
        }
        if (attempt < 2 && error instanceof NetworkError) { await sleep(1500 * (attempt + 1)); continue; }
        throw error;
      }
    }
  };
  return navigator.locks?.request ? navigator.locks.request("thoughts-web-outbox", run) : run();
}

function decide(filename, action, proposals) {
  const operationId = uuid4();
  return withSequence((sequence) => postJson("/v1/agent-proposal-decisions", {
    operation_id: operationId, device_sequence: sequence, filename, action,
    proposals: proposals.map((p) => ({ id: p.id, source_file: p.source_file, source_sha256: p.source_sha256, wrapper_sha256: p.wrapper_sha256 })),
  }));
}

function undo(resolutionId) {
  const operationId = uuid4();
  return withSequence((sequence) => postJson(`/v1/agent-proposal-resolutions/${encodeURIComponent(resolutionId)}/undo`,
    { operation_id: operationId, device_sequence: sequence }));
}

// ---------- Changed words ----------

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

/** Unchanged text far from a change folds to "…", which opens it again. */
function sameText(text, position, total) {
  const first = position === 0;
  const last = position === total - 1;
  const keepBefore = first ? 0 : FOLD_KEEP;
  const keepAfter = last ? 0 : FOLD_KEEP;
  if (text.length <= keepBefore + keepAfter + 40) return text;
  const fold = h("button", { class: "pw-fold", type: "button", title: "Show the unchanged text" }, "…");
  const hidden = text.slice(keepBefore, text.length - keepAfter);
  fold.addEventListener("click", () => fold.replaceWith(hidden));
  return [text.slice(0, keepBefore), fold, text.slice(text.length - keepAfter)];
}

// Inline and Side by side show TeX's escaped characters as the PDF does (\% as %, ~ as a space);
// the LaTeX view keeps the source exactly.
const TEX_ESCAPE = /\\([%&_#${}])|~/g;
function shown(text, path) {
  if (!/\.tex$/i.test(String(path || ""))) return text;
  return text.replace(TEX_ESCAPE, (match, char) => char ?? "\u00a0");
}

function wordView(proposal, view) {
  const words = (proposal.words || []).map((w) => ({ ...w, text: shown(w.text, proposal.source_file) }));
  if (view === "latex") {
    return h("div", { class: "pw-latex" },
      h("div", { class: "pw-label" }, "Original"),
      h("pre", { class: "pw-pre" }, proposal.original || h("span", { class: "muted" }, "(nothing: the proposal adds text)")),
      h("div", { class: "pw-label" }, "Proposed"),
      h("pre", { class: "pw-pre" }, proposal.replacement || h("span", { class: "muted" }, "(nothing: the proposal removes text)")));
  }
  const pieces = (keep) => {
    const kept = words.filter((w) => keep.includes(w.op));
    return kept.map((w, index) => {
      if (w.op === "same") return h("span", {}, sameText(w.text, index, kept.length));
      return h(w.op === "added" ? "ins" : "del", {}, w.text);
    });
  };
  const side = (keep, empty) => {
    const shownPieces = pieces(keep);
    return shownPieces.length ? shownPieces : h("span", { class: "muted" }, empty);
  };
  if (view === "side") {
    return h("div", { class: "pw-side" },
      h("div", {}, h("div", { class: "pw-label" }, "Original"), h("div", { class: "pw" }, side(["same", "removed"], "(nothing)"))),
      h("div", {}, h("div", { class: "pw-label" }, "Proposed"), h("div", { class: "pw" }, side(["same", "added"], "(removed)"))));
  }
  return h("div", { class: "pw" }, pieces(["same", "removed", "added"]));
}

function conversationLine(proposal) {
  const c = proposal.conversation || {};
  const name = c.title || (proposal.conversation_url?.startsWith("codex://") ? "a Codex conversation" : "an agent conversation");
  const url = proposal.conversation_url || "";
  // Only a Claude Code session opens in a browser (agent-proposals.md 3.6); a Codex thread opens on its computer.
  const label = url.startsWith("https://claude.ai/code/session_")
    ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer", title: "Open the conversation" }, name)
    : h("span", { title: url || null }, name);
  const extra = [c.session_name, c.device_name].filter(Boolean).join(" · ");
  return h("div", { class: "proposal-by small muted", title: `Conversation ${proposal.conversation_id}` },
    "By ", label, extra ? ` · ${extra}` : "");
}

function fileName(path) { return String(path || "").split("/").pop(); }

// ---------- The panel ----------

/**
 * attachProposals({filename, shell, button, getViewer, pdfSha256, redraw, open, onCount, onRebuilt})
 * shell: the viewer's outer element (gets "proposals-open", which makes room on wide screens);
 * button: the viewer bar's Proposals button; redraw(): draw the viewer's overlays again;
 * onCount(n): the pending count changed; onRebuilt(sha): the PDF was rebuilt after a decision.
 * Returns {overlays(sha), refresh(), dispose()}.
 */
export function attachProposals({ filename, shell, button, getViewer, pdfSha256, redraw, open: startOpen = false, onCount, rebuilt }) {
  let alive = true;
  let available = false;
  let data = null; // the last list
  let loading = null;
  let busy = false;
  let focusId = null;
  let isOpen = false;
  let view = VIEWS.some(([id]) => id === store.get(VIEW_KEY)) ? store.get(VIEW_KEY) : "inline";
  let watchTimer = 0;
  let lastDecision = null; // {operation_id, label}
  let waitingRebuild = false; // a decision made here waits for its rebuilt PDF

  const count = h("span", { class: "proposals-count" });
  const status = h("div", { class: "proposal-status", "aria-live": "polite" });
  const list = h("div", { class: "proposal-list" });
  const acceptAll = h("button", { class: "btn small", type: "button" }, "Accept all");
  const rejectAll = h("button", { class: "btn small", type: "button" }, "Reject all");
  const reload = h("button", { class: "btn small ghost", type: "button", title: "Load the proposals again" }, "Reload");
  const close = h("button", { class: "btn small ghost icon", type: "button", title: "Close", "aria-label": "Close the proposals" }, "×");
  const seg = h("div", { class: "seg proposal-views", role: "group", "aria-label": "How changes are shown" },
    VIEWS.map(([id, label]) => h("button", { type: "button", dataset: { view: id }, "aria-pressed": String(view === id) }, label)));
  const panel = h("aside", { class: "proposal-panel", "aria-label": "Agent proposals", hidden: true },
    h("div", { class: "proposal-head" },
      h("h2", {}, "Proposals ", count),
      close),
    h("div", { class: "proposal-tools" }, seg, h("span", { class: "spacer" }), reload, rejectAll, acceptAll),
    status, list);
  document.body.append(panel);

  const setStatus = (kind, ...content) => {
    status.className = "proposal-status" + (kind ? " notice " + kind : "");
    status.replaceChildren(...content.filter(Boolean));
  };

  const proposals = () => data?.proposals || [];

  const setOpen = (value) => {
    isOpen = value && available;
    panel.hidden = !isOpen;
    shell.classList.toggle("proposals-open", isOpen);
    button.setAttribute("aria-pressed", String(isOpen));
    redraw();
  };

  const updateButton = () => {
    const n = proposals().length;
    button.hidden = !available || (n === 0 && !isOpen);
    button.textContent = n ? `Proposals (${n})` : "Proposals";
    count.textContent = data ? String(n) : "";
    acceptAll.disabled = rejectAll.disabled = busy || n === 0;
    acceptAll.textContent = n > 1 ? `Accept all ${n}` : "Accept all";
    rejectAll.textContent = n > 1 ? `Reject all ${n}` : "Reject all";
    reload.disabled = busy;
    for (const b of list.querySelectorAll(".proposal-actions .btn")) b.disabled = busy;
  };

  const card = (proposal) => {
    const time = parseTime(proposal.created_at);
    const actions = h("div", { class: "proposal-actions" },
      proposal.places ? h("button", { class: "btn small ghost", type: "button", on: { click: () => showInPdf(proposal) } }, "Show in PDF") : null,
      h("span", { class: "spacer" }),
      h("button", { class: "btn small", type: "button", on: { click: () => decideSome("reject", [proposal]) } }, "Reject"),
      h("button", { class: "btn small primary", type: "button", on: { click: () => decideSome("accept", [proposal]) } }, "Accept"));
    const move = proposal.move
      ? h("p", { class: "notice small" }, proposal.move.half === "cut"
        ? "Moves a review card passage away from here. Deciding it decides its other half too"
        : "Inserts a review card passage moved from elsewhere. Deciding it decides its other half too",
      proposal.move.partner_source && proposal.move.partner_source !== proposal.source_file ? ` (in ${fileName(proposal.move.partner_source)}).` : ".")
      : null;
    const el = h("article", { class: "proposal-card" + (proposal.id === focusId ? " current" : ""), dataset: { id: proposal.id }, tabindex: "-1" },
      h("div", { class: "proposal-meta small muted" },
        h("span", { title: proposal.source_file }, `${fileName(proposal.source_file)}, line ${proposal.line}`),
        time != null ? h("span", { title: formatFull(time) }, formatWhen(time)) : null),
      h("p", { class: "proposal-why" }, proposal.explanation_text || "(no explanation)"),
      conversationLine(proposal),
      move,
      wordView(proposal, view),
      actions);
    el.addEventListener("click", (event) => {
      if (event.target.closest("button, a")) return;
      focus(proposal.id, { scrollPdf: true });
    });
    return el;
  };

  const draw = () => {
    if (!alive) return;
    const items = proposals();
    if (!data) {
      list.replaceChildren(h("p", { class: "small muted proposal-empty" }, "Loading the proposals…"));
    } else if (!items.length) {
      list.replaceChildren(h("p", { class: "small muted proposal-empty" }, "No pending proposals in this document."));
    } else {
      list.replaceChildren(...items.map(card));
    }
    if (data?.issues?.length) {
      list.append(h("div", { class: "notice warn small proposal-issues" },
        `${plural(data.issues.length, "proposal", "proposals")} cannot be decided here: ${data.issues.length === 1 ? "its" : "their"} markup is broken. Fix ${data.issues.length === 1 ? "it" : "them"} on the Mac: `,
        data.issues.map((issue, index) => [index ? ", " : "", h("span", { class: "mono", title: issue.code }, `${fileName(issue.source_file)}:${issue.line}`)]),
        "."));
    }
    updateButton();
  };

  const load = () => {
    loading ??= getJson(`/v1/agent-proposals?filename=${encodeURIComponent(filename)}`).then((body) => {
      if (!alive) return data;
      data = body;
      if (focusId && !proposals().some((p) => p.id === focusId)) focusId = null;
      draw();
      onCount?.(proposals().length);
      redraw();
      return data;
    }).finally(() => { loading = null; });
    return loading;
  };

  const focus = (id, { scrollPanel = false, scrollPdf = false } = {}) => {
    focusId = id;
    for (const el of list.querySelectorAll(".proposal-card")) el.classList.toggle("current", el.dataset.id === id);
    if (scrollPanel) list.querySelector(`.proposal-card[data-id="${CSS.escape(id)}"]`)?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    const proposal = proposals().find((p) => p.id === id);
    if (scrollPdf && proposal?.places) showInPdf(proposal);
    else redraw();
  };

  const showInPdf = (proposal) => {
    focusId = proposal.id;
    for (const el of list.querySelectorAll(".proposal-card")) el.classList.toggle("current", el.dataset.id === proposal.id);
    redraw();
    const viewer = getViewer();
    const first = proposal.places?.pages?.[0];
    if (!viewer || !first) return;
    if (proposal.places.pdf_sha256 !== pdfSha256) {
      setStatus("warn", "This PDF is older than the proposal's place in it; the place shows once the rebuilt PDF is open.");
      return;
    }
    const top = Math.min(...first.rects.map((r) => r[1]));
    viewer.scrollToPage(first.page, { fraction: Math.max(0, top - 0.12) });
  };

  const refusal = (error) => {
    if (error instanceof ApiError && error.code === "source_changed") {
      return "The source changed since these proposals were loaded (an edit on another device, or an agent). Nothing was decided. The list is loaded again: check it and decide again.";
    }
    if (error instanceof ApiError && (error.code === "move_incomplete" || error.code === "move_ambiguous")) {
      return "This proposal moves a review card passage, and its other half is no longer pending in exactly one place, so it cannot be decided here. Nothing was decided.";
    }
    if (error instanceof ApiError && error.status === 409) {
      return `This proposal can no longer be decided here (${error.code || "refused"}). Nothing was decided; the list is loaded again.`;
    }
    if (error instanceof NetworkError) {
      return "Cannot reach the Thoughts server. If the decision did not arrive nothing changed; the list shows what the server has.";
    }
    return describeError(error);
  };

  const decideSome = async (action, chosen) => {
    if (busy || !chosen.length) return;
    busy = true;
    updateButton();
    const word = action === "accept" ? "Accepting" : "Rejecting";
    setStatus("", h("span", { class: "spinner", "aria-hidden": "true" }), ` ${word} ${plural(chosen.length, "proposal", "proposals")}…`);
    let record = null;
    try {
      record = await decide(filename, action, chosen);
    } catch (error) {
      setStatus(error instanceof ApiError && error.code === "source_changed" ? "warn" : "error", refusal(error));
    }
    busy = false;
    if (record) {
      const done = `${action === "accept" ? "Accepted" : "Rejected"} ${plural(chosen.length, "proposal", "proposals")}.`;
      lastDecision = { operationId: record.operation_id, label: done };
      afterDecision(done, record);
    }
    load().catch((error) => setStatus("error", "The proposals did not load again: " + describeError(error)));
    updateButton();
  };

  const undoButton = () => {
    if (!lastDecision) return null;
    const decision = lastDecision;
    return h("button", { class: "btn small ghost", type: "button", on: { click: async () => {
      if (busy) return;
      busy = true;
      updateButton();
      setStatus("", h("span", { class: "spinner", "aria-hidden": "true" }), " Undoing…");
      try {
        const record = await undo(decision.operationId);
        lastDecision = null;
        afterDecision("Undone: the proposals are pending again.", record, "The PDF does not change.");
      } catch (error) {
        setStatus("error", "Undo did not work: " + (error instanceof ApiError && error.status === 409
          ? "the source changed since the decision, or it was undone already." : describeError(error)));
      }
      busy = false;
      load().catch(() => {});
      updateButton();
    } } }, "Undo");
  };

  /** Says what happens to the PDF, and offers the rebuilt one when it arrives. */
  const afterDecision = (done, record, unchanged = "The PDF already shows the accepted text.") => {
    clearTimeout(watchTimer);
    const impact = record?.result?.render_impact;
    // An accept that only drops markup leaves the PDF as it is, unless an earlier decision here
    // still waits for its rebuild: then this one is in that rebuild too, so keep watching.
    if (impact === "anchor_only" && !waitingRebuild) {
      setStatus("ok", `${done} ${unchanged}`, " ", undoButton());
      return;
    }
    waitingRebuild = true;
    setStatus("ok", `${done} The PDF is being rebuilt…`, " ", undoButton());
    const started = Date.now();
    const tick = async () => {
      if (!alive) return;
      let sha = null;
      try { sha = await rebuilt.check(); } catch { /* try again */ }
      if (!alive) return;
      if (sha && sha !== pdfSha256) {
        waitingRebuild = false;
        setStatus("ok", `${done} The rebuilt PDF is ready.`, " ",
          h("button", { class: "btn small primary", type: "button", on: { click: () => rebuilt.show(sha) } }, "Show it"), " ", undoButton());
        return;
      }
      if (Date.now() - started > WATCH_LIMIT_MS) {
        setStatus("warn", `${done} The rebuilt PDF has not arrived yet; open the document again later.`, " ", undoButton());
        return;
      }
      watchTimer = setTimeout(tick, WATCH_MS);
    };
    watchTimer = setTimeout(tick, WATCH_MS);
  };

  const decideAll = async (action) => {
    const items = proposals();
    if (!items.length || busy) return;
    const verb = action === "accept" ? "Accept" : "Reject";
    const sure = await openDialog((closeDialog) => h("div", { class: "dialog-body" },
      h("h2", {}, `${verb} all ${plural(items.length, "proposal", "proposals")}?`),
      h("p", {}, action === "accept"
        ? "Every proposed text replaces its original in the sources of this document."
        : "Every original text stays and the proposed texts are dropped."),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => closeDialog(false) } }, "Cancel"),
        h("button", { class: "btn primary", type: "button", on: { click: () => closeDialog(true) } }, `${verb} all`))));
    if (sure) decideSome(action, items);
  };

  seg.addEventListener("click", (event) => {
    const target = event.target.closest("button[data-view]");
    if (!target) return;
    view = target.dataset.view;
    store.set(VIEW_KEY, view);
    for (const b of seg.querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.view === view));
    draw();
  });
  acceptAll.addEventListener("click", () => decideAll("accept"));
  rejectAll.addEventListener("click", () => decideAll("reject"));
  reload.addEventListener("click", () => { setStatus(""); load().catch((error) => setStatus("error", describeError(error))); });
  close.addEventListener("click", () => setOpen(false));
  button.addEventListener("click", () => {
    setOpen(!isOpen);
    if (isOpen && !data) load().catch((error) => setStatus("error", describeError(error)));
  });
  const onKey = (event) => {
    if (event.key === "Escape" && isOpen && !document.querySelector("dialog[open]") && panel.contains(document.activeElement)) setOpen(false);
  };
  document.addEventListener("keydown", onKey);

  proposalsAvailable().then((ok) => {
    if (!alive) return;
    available = ok;
    if (!ok) return;
    draw();
    if (startOpen) setOpen(true);
    load().catch((error) => { if (isOpen) setStatus("error", "The proposals did not load: " + describeError(error)); });
  });

  return {
    /** Overlays for the PDF on screen: each proposal's place while the panel is open. */
    overlays(sha) {
      if (!isOpen) return [];
      const out = [];
      for (const proposal of proposals()) {
        if (proposal.places?.pdf_sha256 !== sha) continue;
        for (const page of proposal.places.pages) {
          for (const rect of page.rects) {
            out.push({
              page: page.page, rect, kind: "proposal", className: proposal.id === focusId ? "current" : "",
              title: proposal.explanation_text || "Agent proposal",
              onClick: () => focus(proposal.id, { scrollPanel: true }),
            });
          }
        }
      }
      return out;
    },
    refresh: () => load(),
    dispose() {
      alive = false;
      clearTimeout(watchTimer);
      document.removeEventListener("keydown", onKey);
      shell.classList.remove("proposals-open");
      panel.remove();
    },
  };
}

// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Agent notes (protocol/agent-notes.md): the list newest first, one note with its picture, message
// and replies, and a text reply. Live updates come from GET /v1/agent-notes/changes, which is held
// until any note or reply arrives and records nothing (no inbox listener, no delivery).

import { ApiError, NetworkError, describeError, getBlob, getJson, postJson, session } from "./api.js";
import { clear, fill, formatFull, formatWhen, h, parseTime, stateView, store, toast, uuid4 } from "./dom.js";

const LIST_LIMIT = 200;
const DRAFT_KEY = (noteId) => `thoughts.web.reply-draft.${noteId}`;

export const isMine = (note) => !!session.deviceId && note.sender_device_id === session.deviceId;
/** A page the user sent to the agents from the phone or the Mac: not a note to answer. */
export const isPage = (note) => note?.origin?.kind === "phone_page";
export const isUnread = (note) => !isMine(note) && !isPage(note) && !note.opened_at;

function senderLabel(note) {
  const agent = note.origin && typeof note.origin.agent === "string" ? note.origin.agent : "";
  const device = note.sender_device_id || "";
  if (isPage(note)) return "Your page";
  if (agent && device) return `${agent[0].toUpperCase()}${agent.slice(1)} · ${device}`;
  return agent || device || "Unknown sender";
}

// ---------- Images: fetched with the bearer token, shown through blob URLs ----------

const imageUrls = new Map(); // path -> Promise<string>
const imageBlobs = new Map(); // path -> Promise<Blob>

function blobFor(path) {
  if (!imageBlobs.has(path)) {
    const pending = getBlob(path);
    pending.catch(() => imageBlobs.delete(path));
    imageBlobs.set(path, pending);
  }
  return imageBlobs.get(path);
}

export function imageUrl(path) {
  if (!imageUrls.has(path)) {
    const pending = blobFor(path).then((blob) => URL.createObjectURL(blob));
    pending.catch(() => imageUrls.delete(path));
    imageUrls.set(path, pending);
  }
  return imageUrls.get(path);
}

export function forgetImages() {
  for (const pending of imageUrls.values()) pending.then((url) => URL.revokeObjectURL(url), () => {});
  imageUrls.clear();
  imageBlobs.clear();
}

/** An <img> that loads `path` with the token once it scrolls near the screen. */
function lazyImage(path, attrs = {}) {
  const img = h("img", { alt: "", decoding: "async", ...attrs });
  const load = () => imageUrl(path).then((url) => { img.src = url; }, () => { img.classList.add("failed"); });
  if ("IntersectionObserver" in window) {
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) { observer.disconnect(); load(); }
    }, { rootMargin: "300px" });
    observer.observe(img);
  } else {
    load();
  }
  return img;
}

function openLightbox(path) {
  const img = h("img", { alt: "" });
  const box = h("div", { class: "lightbox", role: "dialog", "aria-label": "Picture", tabindex: "-1" }, img);
  const close = () => { box.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (event) => { if (event.key === "Escape") close(); };
  box.addEventListener("click", close);
  document.addEventListener("keydown", onKey);
  document.body.append(box);
  box.focus();
  imageUrl(path).then((url) => { img.src = url; }, () => close());
}

// ---------- The store: the list and the live loop ----------

class NotesStore {
  constructor() {
    this.notes = [];
    this.loaded = false;
    this.error = null;
    this.live = "off"; // off | connecting | on | polling | error
    this.listeners = new Set();
    this.running = false;
    this.controller = null;
  }

  subscribe(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit() { for (const fn of this.listeners) fn(this); }

  get unreadCount() { return this.notes.filter(isUnread).length; }
  find(noteId) { return this.notes.find((note) => note.note_id === noteId) || null; }

  async refresh() {
    try {
      const answer = await getJson(`/v1/agent-notes?limit=${LIST_LIMIT}`, { signal: this.controller?.signal });
      this.notes = (answer.notes || []).filter((note) => !note.deleted);
      this.loaded = true;
      this.error = null;
    } catch (error) {
      if (error?.name === "AbortError") throw error;
      this.error = error;
      if (!this.loaded) this.emit();
      throw error;
    }
    this.emit();
  }

  /** Replaces one note in the list (after a reply or a receipt) without asking for the whole list. */
  put(note) {
    const index = this.notes.findIndex((n) => n.note_id === note.note_id);
    if (index >= 0) this.notes[index] = { ...this.notes[index], ...note };
    else this.notes.unshift(note);
    this.emit();
  }

  setLive(state) { if (this.live !== state) { this.live = state; this.emit(); } }

  start() {
    if (this.running) return;
    this.running = true;
    this.controller = new AbortController();
    this.loop(this.controller.signal);
  }

  stop() {
    this.running = false;
    this.controller?.abort();
    this.controller = null;
    this.notes = [];
    this.loaded = false;
    this.live = "off";
  }

  async loop(signal) {
    let cursor = null;
    let delay = 2000;
    const sleep = (ms) => new Promise((resolve) => {
      const timer = setTimeout(resolve, ms);
      signal.addEventListener("abort", () => { clearTimeout(timer); resolve(); }, { once: true });
    });
    this.setLive("connecting");
    while (this.running && !signal.aborted) {
      try {
        if (cursor === null) {
          // The cursor first, then the list: nothing that arrives in between is missed.
          const first = await getJson("/v1/agent-notes/changes", { signal });
          await this.refresh();
          cursor = first.cursor;
        } else {
          const answer = await getJson(`/v1/agent-notes/changes?after=${encodeURIComponent(cursor)}&wait=25`, { signal });
          if (answer.changed || answer.cursor !== cursor) await this.refresh();
          cursor = answer.cursor;
        }
        this.setLive("on");
        delay = 2000;
      } catch (error) {
        if (signal.aborted || error?.name === "AbortError") return;
        if (error instanceof ApiError && error.status === 401) return; // the app signs out
        if (error instanceof ApiError && error.status === 404) {
          // A server without agent_note_changes_v1: ask for the list every 30 s instead.
          this.setLive("polling");
          try { await this.refresh(); } catch { /* shown in the list */ }
          await sleep(30000);
          continue;
        }
        this.setLive("error");
        await sleep(delay);
        delay = Math.min(delay * 2, 60000);
        cursor = null;
      }
    }
  }
}

export const notesStore = new NotesStore();

// ---------- Views ----------

function liveBadge(state) {
  const text = { on: "Live", connecting: "Connecting…", polling: "Every 30 s", error: "Reconnecting…", off: "Offline" }[state] || state;
  const kind = state === "on" ? "on" : state === "error" ? "off" : "";
  return h("span", { class: "live " + kind, title: state === "on" ? "New notes and replies appear at once" : "" }, text);
}

function noteItem(note, selected) {
  const unread = isUnread(note);
  const answered = (note.replies || []).length > 0;
  const created = parseTime(note.created_at);
  return h("li", {},
    h("a", {
      class: "list-item note-item" + (unread ? " unread" : ""), href: `#/notes/${encodeURIComponent(note.note_id)}`,
      "aria-current": selected ? "true" : "false",
    },
    // A page of words alone has no picture (agent_note_text_pages_v1).
    note.image_url ? lazyImage(note.image_url, { class: "thumb", width: 52, height: 52 })
      : h("div", { class: "thumb placeholder muted", style: "width:52px;height:52px;display:flex;align-items:center;justify-content:center", "aria-hidden": "true", text: "Aa" }),
    h("div", { class: "grow" },
      h("div", { class: "title" }, note.title),
      h("div", { class: "meta" },
        unread ? h("span", { class: "dot", title: "Not opened yet" }) : null,
        h("span", { text: formatWhen(created) }),
        h("span", { class: "faint", text: "·" }),
        h("span", { class: "ellipsis", style: "max-width: 160px", text: senderLabel(note) }),
        isPage(note) ? h("span", { class: "chip", text: "Page" })
          : isMine(note) ? h("span", { class: "chip", text: "Sent here" })
            : answered ? h("span", { class: "chip ok", text: "Answered" }) : h("span", { class: "chip", text: "Not answered" })))));
}

/** Mounts the Notes tab: the list, and the note `noteId` when given. Returns the unmount. */
export function mount(container, { noteId = null } = {}) {
  const listBody = h("div");
  const detail = h("div", { class: "pane-detail" });
  const liveSlot = h("span");
  const split = h("div", { class: "split" + (noteId ? " has-detail" : "") },
    h("section", { class: "pane-list", "aria-label": "Agent notes" },
      h("div", { class: "pane-head row" }, h("h1", { class: "grow", text: "Agent notes" }), liveSlot),
      listBody),
    detail);
  clear(container).append(split);

  let view = null;
  const renderList = () => {
    liveSlot.replaceChildren(liveBadge(notesStore.live));
    if (!notesStore.loaded) {
      listBody.replaceChildren(notesStore.error
        ? stateView({ title: "Notes are unavailable", text: describeError(notesStore.error), error: true,
          action: h("button", { class: "btn", on: { click: () => notesStore.refresh().catch(() => {}) } }, "Try again") })
        : stateView({ text: "Loading notes…", loading: true }));
      return;
    }
    if (notesStore.notes.length === 0) {
      listBody.replaceChildren(stateView({ title: "No agent notes yet", text: "Notes an agent sends you appear here at once." }));
      return;
    }
    listBody.replaceChildren(h("ul", { class: "list" }, notesStore.notes.map((note) => noteItem(note, note.note_id === noteId))));
  };

  const showDetail = () => {
    if (!noteId) {
      detail.replaceChildren(stateView({ title: "Choose a note", text: "Pick a note on the left to see it and reply." }));
      return;
    }
    view?.destroy();
    view = new NoteView(detail, noteId);
  };

  renderList();
  showDetail();
  const unsubscribe = notesStore.subscribe(() => { renderList(); view?.refreshFromStore(); });
  return () => { unsubscribe(); view?.destroy(); };
}

class NoteView {
  constructor(container, noteId) {
    this.container = container;
    this.noteId = noteId;
    this.note = notesStore.find(noteId);
    this.destroyed = false;
    this.sending = false;
    this.listening = null;
    this.receiptSent = false;
    this.root = h("article", { class: "note-view" });
    clear(container).append(this.root);
    this.load();
  }

  destroy() { this.destroyed = true; }

  async load() {
    if (!this.note) this.root.replaceChildren(stateView({ text: "Loading the note…", loading: true }));
    else this.render();
    try {
      const note = await getJson(`/v1/agent-notes/${encodeURIComponent(this.noteId)}`);
      if (this.destroyed) return;
      this.note = note;
      this.render();
      this.markOpened();
      if (!isPage(note)) this.loadListening();
    } catch (error) {
      if (this.destroyed) return;
      if (!this.note) {
        this.root.replaceChildren(stateView({
          title: error instanceof ApiError && error.status === 404 ? "This note is gone" : "The note did not load",
          text: describeError(error), error: true,
          action: h("a", { class: "btn", href: "#/notes" }, "All notes"),
        }));
      }
    }
  }

  /** The list changed: show new replies of this note without losing the draft. */
  refreshFromStore() {
    const fresh = notesStore.find(this.noteId);
    if (!fresh || this.destroyed || this.sending) return;
    const before = (this.note?.replies || []).length;
    const after = (fresh.replies || []).length;
    if (!this.note || after !== before || fresh.opened_at !== this.note.opened_at) {
      this.note = { ...this.note, ...fresh };
      this.renderReplies();
    }
  }

  async markOpened() {
    const note = this.note;
    // The phone's receipt: the first time a note from another device is shown.
    if (this.receiptSent || !note || note.opened_at || isMine(note) || isPage(note)) return;
    this.receiptSent = true;
    try {
      const updated = await postJson(`/v1/agent-notes/${encodeURIComponent(note.note_id)}/receipt`, { state: "opened" });
      notesStore.put(updated);
    } catch {
      this.receiptSent = false;
    }
  }

  async loadListening() {
    try {
      this.listening = await getJson(`/v1/agent-notes/${encodeURIComponent(this.noteId)}/listening`);
      if (!this.destroyed) this.renderListening();
    } catch { /* older server: nothing to show */ }
  }

  render() {
    const note = this.note;
    const created = parseTime(note.created_at);
    const filename = note.document_filename;
    this.repliesSlot = h("section", { class: "replies", "aria-label": "Replies" });
    this.listeningSlot = h("div");
    fill(this.root,
      h("a", { class: "btn ghost small back", href: "#/notes" }, "← All notes"),
      h("header", { class: "row wrap", style: "gap: 10px; align-items: flex-start" },
        h("div", { class: "grow" },
          h("h1", { text: note.title }),
          h("div", { class: "row wrap small muted", style: "margin-top: 6px" },
            h("time", { datetime: note.created_at, title: formatFull(created), text: formatFull(created) }),
            h("span", { text: "·" }), h("span", { text: senderLabel(note) })))),
      filename || note.review_question ? h("div", { class: "row wrap", style: "gap: 8px" },
        filename ? h("a", { class: "btn small", href: `#/library/doc?file=${encodeURIComponent(filename)}` }, "Open " + filename) : null,
        note.review_question ? h("span", { class: "chip accent", title: "Review card", style: "height:auto;min-height:22px;white-space:normal" }, "Card: " + note.review_question) : null) : null,
      note.message ? h("div", { class: "note-message pre", text: note.message }) : null,
      this.imageView(note),
      this.repliesSlot,
      isPage(note)
        ? h("p", { class: "notice" }, "This is a page you sent to the agents. Their answers arrive as new notes.")
        : this.replyBox(),
    );
    this.renderReplies();
  }

  imageView(note) {
    // A page of words alone: its message, shown above, is all there is.
    if (!note.image_url) return null;
    const width = note.image_width || 1;
    const height = note.image_height || 1;
    const img = h("img", { alt: note.title, width, height, style: { aspectRatio: `${width} / ${height}` } });
    const wrap = h("div", { class: "note-image-wrap", style: { width: `min(100%, ${Math.max(320, Math.min(width, 900))}px)` } }, img);
    img.style.width = "100%";
    imageUrl(note.image_url).then((url) => { img.src = url; }, (error) => {
      wrap.replaceChildren(h("div", { class: "placeholder muted" }, "The picture did not load: " + describeError(error)));
    });
    for (const link of note.links || []) {
      const [x, y, w, hgt] = link.rect || [];
      if (![x, y, w, hgt].every(Number.isFinite)) continue;
      const style = { left: `${x * 100}%`, top: `${y * 100}%`, width: `${w * 100}%`, height: `${hgt * 100}%` };
      const label = link.label || link.href;
      const pdf = /^thoughts-pdf-link:([^?#]+\.pdf)(?:\?(.*))?$/i.exec(link.href || "");
      if (pdf) {
        const params = new URLSearchParams(pdf[2] || "");
        const page = Number(params.get("page"));
        const target = `#/library/doc?file=${encodeURIComponent(decodeURIComponent(pdf[1]))}` + (Number.isFinite(page) ? `&page=${page + 1}` : "");
        wrap.append(h("a", { class: "note-link", href: target, title: label, "aria-label": label, style }));
      } else if (/^https?:\/\//i.test(link.href || "")) {
        wrap.append(h("a", { class: "note-link", href: link.href, target: "_blank", rel: "noopener noreferrer", title: label, "aria-label": label, style }));
      }
    }
    return wrap;
  }

  renderReplies() {
    if (!this.repliesSlot) return;
    const replies = this.note?.replies || [];
    if (replies.length === 0) { this.repliesSlot.replaceChildren(); return; }
    this.repliesSlot.replaceChildren(
      h("h2", { class: "small muted", style: "text-transform:uppercase;letter-spacing:.06em", text: replies.length === 1 ? "Reply" : `Replies (${replies.length})` }),
      ...replies.map((reply) => {
        const when = parseTime(reply.created_at);
        const fromHere = session.deviceId && reply.device_id === session.deviceId;
        return h("div", { class: "card reply" },
          // A reply of words alone (to a page without a picture) has no picture.
          reply.image_url ? h("img", { class: "thumb", alt: "Reply picture", title: "Show the reply's picture",
            on: { click: () => openLightbox(reply.image_url) } }) : null,
          h("div", { class: "grow" },
            reply.message ? h("p", { class: "pre", text: reply.message }) : h("p", { class: "muted", text: reply.stroke_count ? `${reply.stroke_count} strokes drawn` : "Picture only" }),
            h("p", { class: "small muted", style: "margin-top:4px" },
              formatWhen(when), " · ", fromHere ? "from this browser" : reply.device_id,
              reply.photo ? " · with a photo" : "")),
          reply.photo ? h("img", { class: "thumb", alt: "Photo", title: "Show the photo", on: { click: () => openLightbox(reply.photo.url) } }) : null);
      }));
    // Thumbnails load after they are in the document.
    const thumbs = this.repliesSlot.querySelectorAll("img.thumb");
    let index = 0;
    for (const reply of replies) {
      if (reply.image_url) {
        const img = thumbs[index++];
        imageUrl(reply.image_url).then((url) => { img.src = url; }, () => {});
      }
      if (reply.photo) {
        const photo = thumbs[index++];
        imageUrl(reply.photo.url).then((url) => { photo.src = url; }, () => {});
      }
    }
  }

  renderListening() {
    if (!this.listeningSlot) return;
    const text = listeningText(this.listening, false);
    this.listeningSlot.replaceChildren(text ? h("p", { class: "small muted", text }) : "");
  }

  replyBox() {
    const saved = store.getJson(DRAFT_KEY(this.noteId), null);
    const textarea = h("textarea", { class: "textarea", rows: 3, placeholder: "Reply to the agent…", "aria-label": "Reply", maxlength: 4000 });
    textarea.value = saved?.message || "";
    const send = h("button", { class: "btn primary", type: "button" }, "Send");
    const status = h("div", { "aria-live": "polite" });
    const saveDraft = () => {
      const message = textarea.value;
      const current = store.getJson(DRAFT_KEY(this.noteId), null);
      if (!message.trim()) { store.remove(DRAFT_KEY(this.noteId)); return; }
      // A new text is a new reply; a reply that failed keeps its ID for the retry (idempotent).
      const replyId = current && current.message === message ? current.reply_id : uuid4();
      store.setJson(DRAFT_KEY(this.noteId), { message, reply_id: replyId });
    };
    textarea.addEventListener("input", saveDraft);
    textarea.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); send.click(); }
    });
    send.addEventListener("click", async () => {
      const message = textarea.value.trim();
      if (!message || this.sending) return;
      saveDraft();
      const draft = store.getJson(DRAFT_KEY(this.noteId), null) || { reply_id: uuid4() };
      this.sending = true;
      send.disabled = textarea.disabled = true;
      send.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "Sending…");
      status.replaceChildren();
      try {
        const answer = await sendTextReply(this.note, draft.reply_id, message);
        store.remove(DRAFT_KEY(this.noteId));
        textarea.value = "";
        const { listening, ...reply } = answer;
        const replies = [...(this.note.replies || []).filter((r) => r.reply_id !== reply.reply_id), reply];
        this.note = { ...this.note, replies };
        notesStore.put({ ...this.note });
        this.renderReplies();
        const text = listeningText(listening, true);
        status.replaceChildren(h("p", { class: "notice ok" }, text || "Sent."));
      } catch (error) {
        status.replaceChildren(h("p", { class: "notice error" },
          error instanceof NetworkError ? "Not sent: the server cannot be reached. Your reply is kept here; press Send again." : "Not sent: " + describeError(error)));
      } finally {
        this.sending = false;
        send.disabled = textarea.disabled = false;
        send.textContent = "Send";
        if (!this.destroyed) textarea.focus();
      }
    });
    return h("section", { class: "card reply-box", "aria-label": "Reply" },
      textarea,
      h("div", { class: "row" }, this.listeningSlot, h("div", { class: "row" }, h("span", { class: "small faint kbd-hint", text: "⌘/Ctrl + Enter" }), send)),
      status);
  }
}

/** What the server said about who hears a reply (endpoint 11 / the answer of endpoint 7). */
function listeningText(listening, afterSend) {
  if (!listening) return "";
  const wake = listening.wake;
  if (wake && wake.state === "will_be_woken") {
    return `${wake.title || "The agent's session"} will be woken${wake.machine ? ` (on ${wake.machine})` : ""}.`;
  }
  if (wake && wake.state === "waker_offline") {
    const at = parseTime(wake.fallback_at);
    return `${wake.machine || "The agent's computer"} is offline` + (at ? `; the standby agent answers from ${formatFull(at)}.` : ".");
  }
  if (listening.state === "listening") return afterSend ? "Sent. An agent is listening and will answer." : "An agent is listening.";
  if (listening.state === "not_listening") return afterSend ? "Sent. No agent is listening right now; it is answered when one checks." : "No agent is listening right now.";
  return afterSend ? "Sent." : "";
}

async function blobToBase64(blob) {
  const buffer = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < buffer.length; i += chunk) binary += String.fromCharCode.apply(null, buffer.subarray(i, i + chunk));
  return btoa(binary);
}

/**
 * A typed reply, as the phone sends one without drawing: the note's own picture as the reply
 * image, an empty stroke document of its size, and the message. reply_id makes retries idempotent.
 */
async function sendTextReply(note, replyId, message) {
  // A note without a picture: the words alone (agent_note_text_pages_v1).
  if (!note.image_url) return postJson(`/v1/agent-notes/${encodeURIComponent(note.note_id)}/replies`, { reply_id: replyId, message });
  const blob = await blobFor(note.image_url);
  const mediaType = blob.type === "image/jpeg" || note.media_type === "image/jpeg" ? "image/jpeg" : "image/png";
  const body = {
    reply_id: replyId,
    image: { media_type: mediaType, data_base64: await blobToBase64(blob) },
    strokes: {
      schema_version: 1,
      image_width: note.image_width, image_height: note.image_height,
      source_width: note.image_width, source_height: note.image_height,
      strokes: [],
    },
    message,
  };
  return postJson(`/v1/agent-notes/${encodeURIComponent(note.note_id)}/replies`, body);
}

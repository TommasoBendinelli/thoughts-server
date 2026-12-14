// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Operations for POST /v1/operations, kept in this browser until the server confirms them
// (protocol/README.md: "Clients must persist operations before attempting network delivery and may
// retry the same operation indefinitely"). Each operation keeps its operation_id across retries;
// the device sequence is taken from GET /v1/device-sequence just before each send, and a send that
// meets a sequence another tab or device took is sent again with a fresh one (the server answers a
// retried operation_id as a duplicate).

import { ApiError, NetworkError, getJson, postJson, session } from "./api.js";
import { store } from "./dom.js";

const key = () => `thoughts.web.outbox.${session.deviceId || "device"}`;
const rejectedKey = () => `thoughts.web.outbox-rejected.${session.deviceId || "device"}`;

class Outbox {
  constructor() {
    this.listeners = new Set();
    this.flushing = null;
    this.retryTimer = null;
    this.retryDelay = 5000;
    this.lastError = null;
    this.memory = null;
    window.addEventListener("online", () => this.flush());
    window.addEventListener("storage", (event) => { if (event.key === key()) this.emit(); });
  }

  subscribe(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit() { for (const fn of this.listeners) fn(this); }

  pending() { return store.getJson(key(), null) ?? this.memory ?? []; }
  /** Without storage (a private window) the list lives in memory for this page only. */
  save(list) {
    if (list.length === 0) { store.remove(key()); this.memory = null; return; }
    this.memory = store.setJson(key(), list) ? null : list;
  }
  rejected() { return store.getJson(rejectedKey(), []); }
  get count() { return this.pending().length; }

  /** Stores the operation (without a device sequence), then tries to send it. */
  enqueue(operation) {
    return this.enqueueMany([operation]);
  }

  enqueueMany(operations) {
    this.save(this.pending().concat(operations));
    this.emit();
    return this.flush();
  }

  /** Sends everything waiting; resolves to true when nothing is left. Never rejects. */
  flush() {
    if (!session.token) return Promise.resolve(false);
    if (this.flushing) return this.flushing.then(() => this.count === 0);
    const run = async () => {
      if (navigator.locks?.request) await navigator.locks.request("thoughts-web-outbox", () => this.sendAll());
      else await this.sendAll();
    };
    this.flushing = run().finally(() => { this.flushing = null; this.emit(); });
    return this.flushing.then(() => this.count === 0);
  }

  async sendAll() {
    for (let attempt = 0; attempt < 4; attempt++) {
      const list = this.pending();
      if (list.length === 0) { this.lastError = null; return; }
      const batch = list.slice(0, 200);
      try {
        const state = await getJson("/v1/device-sequence");
        const operations = batch.map((op, index) => ({ ...op, device_sequence: state.next_device_sequence + index }));
        await postJson("/v1/operations", { operations });
        const sent = new Set(batch.map((op) => op.operation_id));
        this.save(this.pending().filter((op) => !sent.has(op.operation_id)));
        this.lastError = null;
        this.retryDelay = 5000;
        this.emit();
      } catch (error) {
        if (error instanceof ApiError && error.status === 409 && /device sequence/i.test(error.detail || "")) continue;
        if (error instanceof ApiError && (error.status === 409 || error.status === 422) && batch.length === 1) {
          // The server refuses this operation for good: keep it aside, so it never blocks the others.
          const rejected = this.rejected();
          rejected.push({ operation: batch[0], detail: error.detail || String(error.status), at: new Date().toISOString() });
          store.setJson(rejectedKey(), rejected.slice(-50));
          this.save(this.pending().filter((op) => op.operation_id !== batch[0].operation_id));
          this.lastError = error;
          this.emit();
          continue;
        }
        if (error instanceof ApiError && (error.status === 409 || error.status === 422)) {
          // One of several is refused: send them one at a time to find it.
          for (const op of batch) await this.sendOne(op);
          continue;
        }
        this.lastError = error;
        if (!(error instanceof ApiError && error.status === 401)) this.scheduleRetry();
        return;
      }
    }
  }

  async sendOne(op) {
    try {
      const state = await getJson("/v1/device-sequence");
      await postJson("/v1/operations", { operations: [{ ...op, device_sequence: state.next_device_sequence }] });
      this.save(this.pending().filter((o) => o.operation_id !== op.operation_id));
    } catch (error) {
      if (error instanceof ApiError && (error.status === 409 || error.status === 422) && !/device sequence/i.test(error.detail || "")) {
        const rejected = this.rejected();
        rejected.push({ operation: op, detail: error.detail || String(error.status), at: new Date().toISOString() });
        store.setJson(rejectedKey(), rejected.slice(-50));
        this.save(this.pending().filter((o) => o.operation_id !== op.operation_id));
      } else {
        throw error;
      }
    }
  }

  /** Forgets what waits (signing out of a session that can no longer send it). */
  discardAll() {
    store.remove(key());
    this.memory = null;
    clearTimeout(this.retryTimer);
    this.emit();
  }

  scheduleRetry() {
    clearTimeout(this.retryTimer);
    this.retryTimer = setTimeout(() => this.flush(), this.retryDelay);
    this.retryDelay = Math.min(this.retryDelay * 2, 5 * 60000);
  }

  describeState() {
    const count = this.count;
    if (!count) return "";
    const what = count === 1 ? "1 answer waits to upload" : `${count} answers wait to upload`;
    if (this.lastError instanceof NetworkError) return what + " (offline; retrying)";
    return what;
  }
}

export const outbox = new Outbox();

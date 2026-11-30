// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// The Thoughts server API with the signed-in person's bearer token.
// The app is served by the server itself (/app/), so every request goes to the same origin.

import { store } from "./dom.js";

export const KEYS = {
  token: "thoughts.web.token",
  deviceId: "thoughts.web.device_id",
  username: "thoughts.web.username",
  library: "thoughts.web.library",
  web: "thoughts.web.web_session",
  theme: "thoughts.web.theme",
  // sessionStorage: the username and invite the connect page hands to the sign-in (connect.js).
  connect: "thoughts.web.connect",
};

export class ApiError extends Error {
  constructor(status, detail, body = null, retryAfter = null) {
    super(detail || `Request failed (${status})`);
    this.status = status;
    this.detail = detail;
    this.body = body;
    this.code = body && typeof body === "object" ? body.error_code || null : null;
    this.retryAfter = retryAfter;
  }
}

/** The network failed (offline, server down): not an answer from the server. */
export class NetworkError extends Error {
  constructor(cause) {
    super("Cannot reach the Thoughts server");
    this.cause = cause;
  }
}

const listeners = new Set();
/** Called with no arguments when a request with the stored token is refused with 401. */
export function onUnauthorized(fn) { listeners.add(fn); return () => listeners.delete(fn); }

export const session = {
  token: store.get(KEYS.token),
  deviceId: store.get(KEYS.deviceId),
  username: store.get(KEYS.username),
  library: store.getJson(KEYS.library, null),
  /** A username-and-password session (POST /v1/web/login), not a pasted device token. */
  web: store.get(KEYS.web) === "1",
  set({ token, device_id, username, library, web }) {
    this.token = token;
    this.deviceId = device_id || null;
    this.username = username || null;
    this.library = library || null;
    this.web = !!web;
    store.set(KEYS.token, token);
    if (this.web) store.set(KEYS.web, "1"); else store.remove(KEYS.web);
    if (device_id) store.set(KEYS.deviceId, device_id); else store.remove(KEYS.deviceId);
    if (username) store.set(KEYS.username, username); else store.remove(KEYS.username);
    if (library) store.setJson(KEYS.library, library); else store.remove(KEYS.library);
  },
  update(fields) {
    this.set({ token: this.token, device_id: this.deviceId, username: this.username, library: this.library, web: this.web, ...fields });
  },
  clear() {
    this.token = this.deviceId = this.username = this.library = null;
    this.web = false;
    for (const key of [KEYS.token, KEYS.deviceId, KEYS.username, KEYS.library, KEYS.web]) store.remove(key);
  },
};

/**
 * fetch with the bearer token. Returns the Response for 2xx/304; throws ApiError otherwise
 * (and NetworkError when the request never got an answer). `token` overrides the stored one.
 */
export async function request(path, { method = "GET", json, body, headers = {}, signal, token, auth = true, cache = "no-store" } = {}) {
  const init = { method, headers: { ...headers }, signal, cache, credentials: "omit" };
  const bearer = token ?? session.token;
  if (auth && bearer) init.headers.Authorization = "Bearer " + bearer;
  if (json !== undefined) {
    init.body = JSON.stringify(json);
    init.headers["Content-Type"] = "application/json";
  } else if (body !== undefined) {
    init.body = body;
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new NetworkError(error);
  }
  if (response.ok || response.status === 304) return response;
  let parsed = null;
  let detail = "";
  try {
    const text = await response.text();
    try { parsed = JSON.parse(text); } catch { parsed = text; }
  } catch { /* no body */ }
  if (parsed && typeof parsed === "object") {
    detail = typeof parsed.detail === "string" ? parsed.detail
      : Array.isArray(parsed.detail) ? parsed.detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
        : "";
  } else if (typeof parsed === "string" && parsed.length < 300) {
    detail = parsed;
  }
  const retry = response.headers.get("Retry-After");
  const error = new ApiError(response.status, detail || response.statusText, parsed, retry ? Number(retry) : null);
  if (response.status === 401 && auth && token === undefined && session.token) {
    for (const fn of listeners) fn(error);
  }
  throw error;
}

export async function getJson(path, options) {
  const response = await request(path, options);
  if (response.status === 204) return null;
  return response.json();
}

export async function postJson(path, json, options = {}) {
  const response = await request(path, { ...options, method: options.method || "POST", json });
  if (response.status === 204) return null;
  const text = await response.text();
  return text ? JSON.parse(text) : null;
}

export async function getBlob(path, options = {}) {
  // Images and objects are immutable (ETag = SHA-256): the browser cache may keep them.
  const response = await request(path, { cache: "default", ...options });
  return response.blob();
}

/** The bytes of a response, reporting progress (0..1, or null when the size is unknown). */
export async function getBytes(path, { onProgress, signal } = {}) {
  const response = await request(path, { signal, cache: "default" });
  const total = Number(response.headers.get("Content-Length")) || 0;
  if (!response.body || !onProgress) return new Uint8Array(await response.arrayBuffer());
  const reader = response.body.getReader();
  const chunks = [];
  let received = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    received += value.byteLength;
    onProgress(total ? received / total : null, received);
  }
  const out = new Uint8Array(received);
  let offset = 0;
  for (const chunk of chunks) { out.set(chunk, offset); offset += chunk.byteLength; }
  return out;
}

/** A readable message for any failure. */
export function describeError(error) {
  if (error instanceof NetworkError) return "Cannot reach the Thoughts server. Check the connection and try again.";
  if (error instanceof ApiError) {
    if (error.status === 401) return "Your session ended. Please sign in again.";
    if (error.status === 403) return error.detail || "Not allowed.";
    if (error.status === 404) return error.detail && error.detail !== "Not Found" ? error.detail : "Not found on the server.";
    if (error.status === 429) return "Too many attempts. Please wait a moment and try again.";
    if (error.status >= 500) return "The server had a problem (" + error.status + "). Try again shortly.";
    return error.detail || `The server refused the request (${error.status}).`;
  }
  return error?.message || String(error);
}

let healthPromise = null;
/** /v1/health capabilities, fetched once per page load. */
export function capabilities() {
  healthPromise ??= getJson("/v1/health", { auth: false })
    .then((health) => new Set(health.capabilities || []))
    .catch(() => { healthPromise = null; return new Set(); });
  return healthPromise;
}

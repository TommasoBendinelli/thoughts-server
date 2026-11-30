// SPDX-License-Identifier: GPL-2.0-or-later
// SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
// Server agent (protocol/server-agents.md 3 and 10): the person's own Anthropic API key (write-only: the
// server shows only its last four characters), the model, the spending caps and what was spent (#/agent).
// Reached from the account menu when the server lists server_agents_v1.

import { ApiError, capabilities, describeError, getJson, postJson, request } from "./api.js";
import { fill, formatWhen, h, openDialog, parseTime, stateView, toast } from "./dom.js";

export const CAPABILITY = "server_agents_v1";
const SESSION_CAP = { min: 0.05, max: 500 };
const DAY_CAP = { min: 0.05, max: 2000 };

// The server's list (GET /v1/agent-settings "models"); this one only when an answer lacks it.
const KNOWN_MODELS = [
  { id: "claude-opus-5-5", label: "Claude Opus 5.5", usd_per_million_tokens: [{ up_to_prompt_tokens: null, input: 4, output: 20 }] },
  { id: "claude-sonnet-5-5", label: "Claude Sonnet 5.5", usd_per_million_tokens: [{ up_to_prompt_tokens: null, input: 2, output: 10 }] },
  { id: "claude-haiku-5-5", label: "Claude Haiku 5.5", usd_per_million_tokens: [
    { up_to_prompt_tokens: 100000, input: 0.1, output: 0.5 }, { up_to_prompt_tokens: null, input: 0.5, output: 2.5 }] },
];

/** Whether this server runs study sessions for the person (server_agents_v1). */
export async function agentAvailable() {
  return (await capabilities()).has(CAPABILITY);
}

// ---------- Words (pure: no DOM) ----------

/** "$1.23"; an amount above zero that rounds to nothing is "under $0.01". */
export function formatUsd(value) {
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "";
  if (amount > 0 && amount < 0.005) return "under $0.01";
  return "$" + amount.toFixed(2);
}

/** A price per million tokens: "$4", "$0.10". */
function price(value) {
  const amount = Number(value);
  return Number.isInteger(amount) ? `$${amount}` : `$${amount.toFixed(2)}`;
}

/** "$4 in · $20 out per million tokens", with the second rate of a model priced by prompt size. */
export function priceLine(model) {
  const tiers = Array.isArray(model?.usd_per_million_tokens) ? model.usd_per_million_tokens : [];
  if (!tiers.length) return "";
  const [first, ...rest] = tiers;
  let line = `${price(first.input)} in · ${price(first.output)} out per million tokens`;
  if (rest.length && first.up_to_prompt_tokens) {
    const above = rest[0];
    line += ` (prompts up to ${Number(first.up_to_prompt_tokens).toLocaleString("en-US")} tokens; above: ${price(above.input)} in · ${price(above.output)} out)`;
  }
  return line;
}

/** "Key …wxyz · works", "Key …wxyz · refused by Anthropic", "No key yet". */
export function keyLine(settings) {
  if (!settings?.configured) return "No key yet";
  const ending = settings.key_last4 ? `Key …${settings.key_last4}` : "Key saved";
  if (settings.key_status === "ok") return `${ending} · works`;
  if (settings.key_status === "rejected") return `${ending} · refused by Anthropic`;
  return `${ending} · not checked yet`;
}

/** A cap typed by the person: a number in [min, max] with at most two decimals, or null. */
export function parseCap(text, { min, max }) {
  const trimmed = String(text ?? "").trim().replace(/^\$/, "");
  if (!/^\d+(\.\d{1,2})?$|^\.\d{1,2}$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return value >= min && value <= max ? value : null;
}

const STOP_REASONS = {
  cap_session: "Stopped at its cap",
  cap_day: "Stopped at the day cap",
  no_key: "Waits for a key",
  key_rejected: "Key refused",
  key_unreadable: "Waits for your key again",
  billing: "Anthropic could not charge your account",
  refusal: "Claude declined",
  steps: "Paused after many steps",
  busy: "Claude API busy",
  no_prompt: "No prompt",
  error: "Stopped by an error",
};

/** A session's state in a few words ("Running", "Waiting for you", "Stopped at its cap"). */
export function sessionState(session) {
  if (session?.state === "running") return "Running";
  if (session?.stop_reason && STOP_REASONS[session.stop_reason]) return STOP_REASONS[session.stop_reason];
  if (session?.state === "starting") return "Not started";
  return "Waiting for you";
}

/** The server's own words for a refusal (key rejected, model unavailable …), else the usual message. */
export function refusalText(error) {
  if (error instanceof ApiError && error.code && error.detail) return error.detail;
  return describeError(error);
}

// ---------- The page ----------

export function mount(main) {
  let alive = true;
  const page = h("div", { class: "page agent-settings" });
  main.append(page);
  const show = (...children) => { if (alive) fill(page, ...children); };
  show(stateView({ loading: true, text: "Loading the server agent…" }));
  load(show).catch((error) => {
    show(stateView({ title: "Cannot show the server agent", text: describeError(error), error: true,
      action: h("button", { class: "btn", type: "button", on: { click: () => load(show) } }, "Try again") }));
  });
  return () => { alive = false; };
}

const EXPLANATION = "Study sessions you start “On the server” run on this Thoughts server with your own Anthropic "
  + "API key; you pay Anthropic for what they use.";

async function load(show) {
  if (!(await agentAvailable())) {
    show(stateView({ title: "Server agent", text: "This Thoughts server does not run study sessions." }));
    return;
  }
  const [settings, usage] = await Promise.all([
    getJson("/v1/agent-settings"),
    getJson("/v1/agent-settings/usage?days=7").catch((error) => { console.warn(error); return null; }),
  ]);
  if (!settings.available) {
    show(head(), stateView({ title: "Not available", text: "Study sessions are turned off on this Thoughts server." }));
    return;
  }
  render(show, settings, usage);
}

function head() {
  return h("div", { class: "page-head" }, h("h1", { text: "Server agent" }));
}

function render(show, settings, usage) {
  const reload = () => load(show).catch((error) => toast(describeError(error), "error"));
  show(
    head(),
    h("p", { class: "agent-lead muted", text: EXPLANATION }),
    keyCard(settings, reload),
    choicesCard(settings, reload),
    spendingSection(settings, usage));
}

function keyCard(settings, reload) {
  const state = settings.configured
    ? h("span", { class: "chip " + (settings.key_status === "rejected" ? "danger" : settings.key_status === "ok" ? "ok" : ""), text: keyLine(settings) })
    : h("span", { class: "chip", text: keyLine(settings) });
  const input = h("input", {
    class: "input mono", type: "password", autocomplete: "off", spellcheck: "false", autocapitalize: "off",
    placeholder: settings.configured ? "A new key replaces the saved one" : "sk-ant-…", "aria-label": "Anthropic API key",
  });
  const status = h("div", { class: "small", role: "status" });
  const save = h("button", { class: "btn primary", type: "button" }, "Check & save");
  const remove = settings.configured ? h("button", { class: "btn danger", type: "button" }, "Remove key") : null;
  const busy = (on) => { save.disabled = on; if (remove) remove.disabled = on; input.disabled = on; };
  save.addEventListener("click", async () => {
    const key = input.value.trim();
    if (!key) { status.className = "small form-error"; status.textContent = "Paste your Anthropic API key first."; input.focus(); return; }
    busy(true);
    status.className = "small muted";
    status.textContent = "Checking the key with Anthropic…";
    try {
      await postJson("/v1/agent-settings", { api_key: key }, { method: "PUT" });
      input.value = "";
      toast("Key saved", "ok");
      reload();
    } catch (error) {
      busy(false);
      status.className = "small form-error";
      status.textContent = refusalText(error);
    }
  });
  input.addEventListener("keydown", (event) => { if (event.key === "Enter") save.click(); });
  remove?.addEventListener("click", async () => {
    const confirmed = await openDialog((close) => h("div", { class: "dialog-body" },
      h("h2", { text: "Remove your API key?" }),
      h("p", { text: "The server forgets the key, and the model and caps go back to the defaults. Sessions on the server cannot run until you add a key again." }),
      h("div", { class: "dialog-actions" },
        h("button", { class: "btn ghost", type: "button", on: { click: () => close(false) } }, "Cancel"),
        h("button", { class: "btn danger", type: "button", on: { click: () => close(true) } }, "Remove key"))));
    if (!confirmed) return;
    busy(true);
    try {
      await request("/v1/agent-settings", { method: "DELETE" });
      toast("Key removed");
      reload();
    } catch (error) {
      busy(false);
      status.className = "small form-error";
      status.textContent = refusalText(error);
    }
  });
  return h("div", { class: "card agent-card" },
    h("div", { class: "row wrap" }, h("h2", { class: "grow", text: "Anthropic API key" }), state),
    h("p", { class: "small muted" }, "The key goes to the server once and is never shown again, only its last four characters. Make one in the ",
      h("a", { href: "https://console.anthropic.com/settings/keys", target: "_blank", rel: "noopener noreferrer" }, "Anthropic Console"), "."),
    input,
    status,
    h("div", { class: "row wrap" }, save, remove));
}

function choicesCard(settings, reload) {
  const models = Array.isArray(settings.models) && settings.models.length ? settings.models : KNOWN_MODELS;
  const defaults = settings.defaults || {};
  const radios = models.map((model) => {
    const radio = h("input", { type: "radio", name: "agent-model", value: model.id, checked: model.id === settings.model, id: `agent-model-${model.id}` });
    return { radio, row: h("label", { class: "agent-model", for: radio.id }, radio,
      h("span", { class: "grow" },
        h("span", { class: "title", text: model.label + (model.id === defaults.model ? " (default)" : "") }),
        h("span", { class: "small muted", text: priceLine(model) }))) };
  });
  const sessionCap = h("input", { class: "input", type: "number", inputmode: "decimal", min: String(SESSION_CAP.min), max: String(SESSION_CAP.max), step: "0.01",
    value: String(settings.session_cap_usd), id: "agent-session-cap" });
  const dayCap = h("input", { class: "input", type: "number", inputmode: "decimal", min: String(DAY_CAP.min), max: String(DAY_CAP.max), step: "0.01",
    value: String(settings.day_cap_usd), id: "agent-day-cap" });
  const status = h("div", { class: "small", role: "status" });
  const save = h("button", { class: "btn primary", type: "button" }, "Save");
  save.addEventListener("click", async () => {
    const perSession = parseCap(sessionCap.value, SESSION_CAP);
    const perDay = parseCap(dayCap.value, DAY_CAP);
    status.className = "small form-error";
    if (perSession === null) { status.textContent = `The cap per session is from ${formatUsd(SESSION_CAP.min)} to ${formatUsd(SESSION_CAP.max)}.`; sessionCap.focus(); return; }
    if (perDay === null) { status.textContent = `The cap per day is from ${formatUsd(DAY_CAP.min)} to ${formatUsd(DAY_CAP.max)}.`; dayCap.focus(); return; }
    const model = radios.find(({ radio }) => radio.checked)?.radio.value || settings.model;
    save.disabled = true;
    status.className = "small muted";
    status.textContent = "Saving…";
    try {
      await postJson("/v1/agent-settings", { model, session_cap_usd: perSession, day_cap_usd: perDay }, { method: "PUT" });
      toast("Saved", "ok");
      reload();
    } catch (error) {
      save.disabled = false;
      status.className = "small form-error";
      status.textContent = refusalText(error);
    }
  });
  return h("div", { class: "card agent-card" },
    h("h2", { text: "Model" }),
    h("p", { class: "small muted", text: "A new model applies to sessions started after you save." }),
    h("div", { class: "agent-models", role: "radiogroup", "aria-label": "Model" }, radios.map(({ row }) => row)),
    h("h2", { text: "Spending caps" }),
    h("p", { class: "small muted", text: `A session stops when it reaches its cap, and all sessions stop for the day (UTC) at the day cap. Defaults: ${formatUsd(defaults.session_cap_usd ?? 2)} per session, ${formatUsd(defaults.day_cap_usd ?? 10)} per day.` }),
    h("div", { class: "agent-caps" },
      h("div", { class: "field" }, h("label", { for: sessionCap.id, text: "Per session (USD)" }), sessionCap),
      h("div", { class: "field" }, h("label", { for: dayCap.id, text: "Per day (USD)" }), dayCap)),
    status,
    h("div", { class: "row" }, save));
}

function spendingSection(settings, usage) {
  const today = settings.usage_today || {};
  const calls = Number(today.api_calls) || 0;
  const sessions = Array.isArray(usage?.sessions) ? usage.sessions : null;
  const labels = Object.fromEntries((settings.models || KNOWN_MODELS).map((model) => [model.id, model.label]));
  return h("div", { class: "section" },
    h("h2", { text: "Spending" }),
    h("div", { class: "card agent-card" },
      h("div", { class: "row wrap" },
        h("strong", { class: "grow", text: `Today: ${formatUsd(today.cost_usd || 0)} of ${formatUsd(settings.day_cap_usd)}` }),
        h("span", { class: "small muted", text: `${calls} call${calls === 1 ? "" : "s"} to Claude (UTC day)` }))),
    sessions === null ? h("div", { class: "notice", text: "The latest sessions could not be loaded." })
      : sessions.length ? h("ul", { class: "list card agent-sessions" }, sessions.map((session) => h("li", {},
        h("div", { class: "list-item" },
          h("div", { class: "grow" },
            h("div", { class: "title ellipsis", text: session.title || "Study session" }),
            h("div", { class: "meta row wrap" },
              h("span", { text: formatWhen(parseTime(session.last_active_at || session.created_at)) }),
              h("span", { class: "faint", text: "·" }),
              h("span", { text: labels[session.model] || session.model || "" }),
              h("span", { class: "faint", text: "·" }),
              h("span", { text: sessionState(session) }))),
          h("strong", { class: "agent-cost", text: formatUsd(session.cost_usd || 0) })))))
        : stateView({ title: "No sessions yet", text: "Start one from the phone: Start a new study session, then Where: On the server." }));
}

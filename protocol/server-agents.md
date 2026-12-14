<!-- SPDX-License-Identifier: GPL-2.0-or-later -->
<!-- SPDX-FileCopyrightText: 2026 Tommaso Bendinelli -->

# Server agents

Capability: `server_agents_v1` (GET /v1/health). Server: `src/thoughts_server/server_agents/`, models in
`models.py`, migration `alembic/versions/0042_server_agents.py`, tests `tests/test_server_agents.py`.

A person who taps **Start** on the phone's "Start a new study session" and chooses **On the server** gets
an agent session that runs on the Thoughts server: on the Claude API, with **their own** Anthropic API key
(they pay their own use; the server's owner never does), with **only Thoughts tools on their own Library**
(no shell, no files, no web), within spending caps they set (defaults: $2 per session, $10 per UTC day).

## 1. Starting a session

The phone sends the page it sends today for a new session (protocol/agent-notes.md, endpoint 1), with one
more origin field:

```json
"origin": {"kind": "phone_page", "start_session": true, "copy_for_agent": true, "where": "server"}
```

* `where: "server"`: a server session. A page without `where` (or with any other value) stays for the
  computers' reply wakers, as before.
* The server claims the page for the new session before it answers the phone's request
  (`POST /v1/agent-notes/handling/{note_id}/claim`, as protocol/agent-notes.md "Who answers"), so no waker
  or responder takes it too. The claim is the Library's agent device `thoughts-server-agent` with the
  session's conversation id, `server-agent:<session id>`.
* Then the person gets a note from the server agent: **"Study session started on the server"** (model,
  caps, today's spend), or **"Study session not started on the server"** with the reason: no API key, the
  key was refused, the day cap is reached, or the page held no prompt. A session that could not start keeps
  its page: a reply to that note (after adding a key, say) starts it with the page's prompt.
* The page's `message` is the session's first prompt. A page older than 24 hours never starts a session.

Every note of a session carries `origin.conversation_id` = its conversation id and `origin.agent`
`thoughts-server-agent`; `origin.kind` is `server_agent` for the agent's answers, `session_started` for the
start note and `server_agent_notice` (with `reason`) for the server's notes about the session.

## 2. Follow-ups

A reply to any of a session's notes, or a page whose `origin.conversation_id` is the session's, resumes
the session: the server is the waker of its own sessions. It is claimed for the session as it is stored
(before the phone's request is answered). The session gets one short pointer turn naming the reply or
page (note id, reply id), never its words: the agent reads it with its `get_note` tool, which also shows
the drawing and photo of the newest reply. Replies and pages that arrive while the session runs are taken
together in its next turn. A session active in the last 24 hours listens for its replies (a reply listener
of the agent device with its conversation id), so the phone shows it as listening.

## 3. Settings (`/v1/agent-settings`)

Any device or web session of the Library (not the agent device itself). Errors are
`{"detail", "error_code"}`.

* `GET /v1/agent-settings` → `{"provider": "anthropic", "available", "configured", "key_last4",
  "key_status": null | "ok" | "rejected", "key_checked_at", "model", "session_cap_usd", "day_cap_usd",
  "defaults": {"model", "session_cap_usd", "day_cap_usd"}, "models": [{"id", "label",
  "usd_per_million_tokens": [{"up_to_prompt_tokens", "input", "output", "cache_write", "cache_read"}]}],
  "usage_today": {"day", "cost_usd", "api_calls", "input_tokens", "output_tokens",
  "cache_creation_input_tokens", "cache_read_input_tokens"}}`. The key itself is never returned by any
  route, only its last four characters. `available` false: this server cannot run agents (turned off with
  `THOUGHTS_SERVER_AGENTS=false`, or without the `anthropic` package); then the capability is not listed.
* `PUT /v1/agent-settings` with any of `{"api_key", "model", "session_cap_usd", "day_cap_usd"}`; what is
  left out stays. A new key is checked first with one free call (`GET /v1/models/{model}` of the Claude
  API) and saved only when it is accepted: `422 key_rejected` when the Claude API refuses it (401/403),
  `422 model_unavailable` when the key works but the model is not available to its organization, `503
  key_check_unavailable` when the Claude API cannot be reached (nothing saved). `model` is one of
  `claude-opus-5-5` (default), `claude-sonnet-5-5`, `claude-haiku-5-5`; `session_cap_usd` 0.05 to 500,
  `day_cap_usd` 0.05 to 2000; anything else `422 invalid_agent_settings`. `503 server_agents_unavailable`
  when `available` is false. Answers as GET. Saving a key clears a refused key's state.
* `DELETE /v1/agent-settings` → `204`: the key and the settings are forgotten (back to the defaults); the
  spending records stay.
* `GET /v1/agent-settings/usage?days=7` (1 to 31) → `{"days": [<usage_today's shape>, ...] (newest first),
  "sessions": [{"session_id", "conversation_id", "title", "state", "stop_reason", "model", "page_note_id",
  "created_at", "last_active_at", "cost_usd", "api_calls", "input_tokens", "output_tokens",
  "cache_creation_input_tokens", "cache_read_input_tokens"}] (the latest 50), "session_cap_usd",
  "day_cap_usd"}`.

A session keeps the model it started with; a new model applies to new sessions (a model switch would
discard the session's prompt cache and thinking).

## 4. The key at rest

The key is sealed with AES-256-GCM (Python `cryptography`) under a server secret of 32 random bytes, with
a fresh nonce per seal and the Library's id as associated data (a sealed key copied into another Library
does not open). The secret is the file `<state_root>/server-agents/secret.key` of each Library, made `0600`
(folder `0700`) on first use, or the one file `THOUGHTS_SERVER_AGENTS_SECRET_FILE` names for every Library.
The database alone holds no usable key. A key that the secret cannot open (the file was replaced) is
reported to the person ("enter your key again"). The key is never logged; requests are logged without it.

## 5. What a session can do

Tools, all on the person's own Library, through the Library's own HTTP API called in-process as the agent
device (section 7): `search_library`, `list_documents`, `read_document` (text by line; an imported PDF's
pages), `read_source` (exact text with line numbers and `source_sha256`), `document_feedback`,
`knowledge_profile` (the connector's classification, vendored), `mental_model`, `note_rules` (the fixed part of the Mental Model),
`list_notes`, `get_note` (a note or page with its replies, and the newest reply's drawing and photo as
images), `send_note`, `create_proposals` (pending agent proposals, written by thoughts-cli as the
connector does; never applied), `create_review_card` (thoughts-cli, only when asked). Nothing else: the
agent device's requests are limited to a fixed list (reading the catalogue, sources, objects, projections,
notes, rules and Mental Model; sending notes; publishing a source with new pending proposals, never a
decision; creating a review card with its markers), and its token works only on the in-process bridge.

`send_note` draws the note's text on a 1200-pixel-wide card on the server (Pillow: title, headings,
lists, bold; math stays as written). The Mac's and the connector's browser renderer is not on the server.
Text that does not fit an 8000-pixel picture continues in the note's `message`.

Every write takes its id from the tool call (a note's `note_id`, a proposal request's `request_id`, a
card's id), so a tool run again after a restart finds what it wrote instead of writing twice.

## 6. The agent loop and the Claude API

* Official `anthropic` Python SDK, Messages API, streamed with `get_final_message`; a manual loop, so that
  each answer's `stop_reason` is handled before any tool runs: `refusal` (nothing of the turn runs; the
  turn is kept but not sent again; the person is told), `max_tokens` (a cut tool call is not run: it gets
  an error result; cut text gets a short "continue", at most twice), `pause_turn` (as cut text),
  `tool_use` (the tools run and their results are the next turn), `end_turn` (the session waits; text the
  agent wrote without sending a note is sent as a note).
* Model as chosen; `thinking: {"type": "adaptive"}`, `output_config: {"effort": "medium"}`, no
  `tool_choice` (auto). On Claude Opus 5.5 and Sonnet 5.5 the server-side refusal fallback is on
  (`betas: ["server-side-fallback-2026-07-01"]`, `fallbacks: "default"`); after a mid-answer fallback only
  the text before the switch is sent back, and the tools after it run.
* Prompt caching: a fixed system prompt and the tool list (sorted, the same bytes every call) with a
  breakpoint on the system prompt, and automatic caching (`cache_control` on the request) for the
  conversation. Dates and ids go in the messages, never in the system prompt.
* History is append-only (`server_agent_turns`): no turn is ever changed or deleted. When a session's
  prompt reaches 100,000 tokens, the model writes a summary of it (same model, system prompt and tools)
  and the session goes on from that summary in a new `epoch`; earlier turns stay as they were. This
  works on every model (the compaction beta is not on every model offered) and never edits a turn.
* At most 40 calls per wake; then the session waits and tells the person.

## 7. Where it runs

In the API process, one worker thread per Library (`ServerAgents`, started and stopped with that
Library's application). The work is waiting on the Claude API, not computing; and the tools are that
Library's own routes, which the thread calls in-process: an `httpx` client whose transport is the
Library's own ASGI application (never the Library router), on the server's event loop. So a session reaches
only its own Library, with that Library's checks and logs. One session runs at a time per Library. The
agent device's token is made at each start and kept in memory only; a request with it that did not come
through the bridge is refused (401).

## 8. Spending

* Before every call the session's spend and the person's spend of the UTC day are checked against the
  caps, and `max_tokens` is cut to what the rest pays for (the prompt priced as a cache read, or as a cache
  write when the cache has likely expired); below 1,024 tokens the cap counts as reached. So one call can
  pass a cap only by what its prompt cost beyond that estimate.
* At a cap the session stops and the person gets one note saying which cap, what was spent, and how to
  raise it (Settings › Server agent); it is not said again until a call runs. A reply after raising the
  cap goes on.
* Each answer's `usage` (input, output, cache write, cache read tokens; per iteration after a fallback) is
  priced in code (`pricing.py`): Opus 5.5 $4 in / $20 out, Sonnet 5.5 $2 / $10, cache reads $0.20 per
  million tokens; Haiku 5.5 $0.10 / $0.50 up to 100,000 prompt tokens and $0.50 / $2.50 above; cache
  writes 1.25 times the input price; Haiku's cache reads 0.1 times its input price; a model not in the
  table at the highest rates. Costs are kept in micro-dollars, rounded up per call, on the turn, the
  session and the day (`server_agent_usage_days`) in one transaction.
* A 401 or 403 marks the key refused (`key_status: "rejected"`); the session stops and the person is told
  once until a new key is saved; no call is made with a refused key. A billing error (402, a spend limit)
  stops the session with one note. Rate limits, overload and connection errors are retried with backoff
  (`retry-after` when given, else 2, 4, 8… seconds, at most 60), at most 5 times; then the event waits 5
  minutes and is tried again, at most 3 times, after which the person is told.

## 9. Storage

Migration `0042_server_agents`: `server_agent_settings` (one row, `id` "library"), `server_agent_sessions`,
`server_agent_turns` (append-only conversation; images of the Library are kept as references to its
objects), `server_agent_events` (the pages and replies waiting for a session; `pending`, `running`, `done`,
`skipped`), `server_agent_cursors` (how far the notes and replies were looked at), `server_agent_usage_days`.
thoughts-cli's request records and the PDFs' page text are under `<state_root>/server-agents/`.

## 10. What the apps show

* Phone, "Start a new study session": a choice **On the server** next to the computers, shown when
  `server_agents_v1` is listed; it adds `"where": "server"` to the page's origin. When
  `GET /v1/agent-settings` says `configured: false`, the choice can say "add your API key first" and open
  the settings.
* Settings › **Server agent** (phone: Settings › Agent notes and prompts; Thoughts Web: the account menu's
  "Server agent…", `#/agent`, listed with `server_agents_v1`): the API key field (write-only: shows "…wxyz" and
  the key state, never the key), Check & save, Remove; model (Opus 5.5 default, Sonnet 5.5, Haiku 5.5,
  with their prices); per-session cap and per-day cap in USD (defaults $2, $10); today's spend and the
  latest sessions with their cost (`/v1/agent-settings/usage`). A note that the person pays for their own
  use with their own key.
* Server agent notes are ordinary agent notes; the phone may mark `origin.agent` `thoughts-server-agent`
  as "Server agent".

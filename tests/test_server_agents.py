# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Server agent sessions (protocol/server-agents.md), with a fake Claude API client: no network."""

from __future__ import annotations

import hashlib
import json
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_agent_notes import alembic_config, image, png_bytes

from alembic import command
from thoughts_server.api import create_app
from thoughts_server.auth import create_device
from thoughts_server.config import Settings
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import (
    AgentNote,
    Base,
    Device,
    ServerAgentEvent,
    ServerAgentSession,
    ServerAgentSettings,
    ServerAgentTurn,
    ServerAgentUsageDay,
    SourceFile,
)
from thoughts_server.multi_library import LibraryRouter
from thoughts_server.server_agents import pricing, runtime
from thoughts_server.server_agents.bridge import BridgeRefused, check

MAC = {"Authorization": "Bearer test-token"}
PHONE = {"Authorization": "Bearer second-token"}
KEY = "sk-ant-api03-" + "Q" * 40 + "wxyz"
OTHER_KEY = "sk-ant-api03-" + "R" * 40 + "abcd"


# --- a fake Claude API ----------------------------------------------------------------------------------


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_final_message(self):
        return self.message


class FakeAnthropic:
    """Answers the agent's calls from ``script`` (messages, exceptions, or functions of the request)."""

    def __init__(self):
        self.script: list = []
        self.calls: list[dict] = []
        self.keys: list[str] = []
        self.retrieve_error: Exception | None = None

    def factory(self, api_key: str):
        self.keys.append(api_key)
        fake = self

        def stream(**params):
            # A deep copy that also proves the request is plain JSON.
            fake.calls.append(json.loads(json.dumps(params)))
            step = fake.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            if callable(step):
                step = step(params)
            return FakeStream(step)

        def retrieve(model_id):
            if fake.retrieve_error is not None:
                raise fake.retrieve_error
            return SimpleNamespace(id=model_id)

        return SimpleNamespace(
            beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)),
            models=SimpleNamespace(retrieve=retrieve),
        )


def usage(input_tokens=100, output_tokens=50, cache_write=0, cache_read=0, **extra) -> dict:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
        **extra,
    }


def answer(*blocks, stop="end_turn", used=None, model="claude-opus-5-5", details=None):
    return SimpleNamespace(
        content=list(blocks),
        stop_reason=stop,
        stop_details=details,
        model=model,
        id=f"msg_{uuid.uuid4().hex[:12]}",
        usage=used or usage(),
    )


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def tool(name: str, arguments: dict, call_id: str | None = None) -> dict:
    return {
        "type": "tool_use",
        "id": call_id or f"toolu_{uuid.uuid4().hex[:16]}",
        "name": name,
        "input": arguments,
    }


def thinking() -> dict:
    return {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}


def api_error(cls, status: int, kind: str, headers: dict | None = None):
    response = httpx2.Response(
        status, headers=headers or {}, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    return cls(f"{kind} for this test", response=response, body={"type": "error", "error": {"type": kind}})


# --- fixtures and helpers -------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_worker(monkeypatch):
    # The tests run the agents' events themselves (ServerAgents.run_pending), one at a time.
    monkeypatch.setattr(runtime, "START_WORKER", False)


@pytest.fixture
def fake() -> FakeAnthropic:
    return FakeAnthropic()


@pytest.fixture
def client(settings, fake):
    with TestClient(create_app(settings)) as active:
        agents = active.app.state.server_agents
        agents.client_factory = fake.factory
        agents.sleep = lambda _seconds: None
        yield active


def agents_of(client):
    return client.app.state.server_agents


def database(client):
    return client.app.state.database.session_factory()


def set_key(client, key: str = KEY, **fields):
    response = client.put("/v1/agent-settings", json={"api_key": key, **fields}, headers=PHONE)
    assert response.status_code == 200, response.text
    return response.json()


def page_body(prompt: str, where: str | None = "server", **origin) -> dict:
    body = {
        "note_id": str(uuid.uuid4()),
        "title": "Eigenvalues",
        "message": prompt,
        "image": image(png_bytes()),
        "origin": {"kind": "phone_page", "start_session": True, "copy_for_agent": True, **origin},
    }
    if where is not None:
        body["origin"]["where"] = where
    return body


def start_page(client, prompt: str = "Explain eigenvalues to me.", **kwargs) -> dict:
    response = client.post("/v1/agent-notes", json=page_body(prompt, **kwargs), headers=PHONE)
    assert response.status_code == 201, response.text
    return response.json()["note"]


def agent_notes(client) -> list[dict]:
    """The notes the server agent sent, oldest first (as the phone sees them)."""
    notes = client.get("/v1/agent-notes", params={"limit": 200}, headers=PHONE).json()["notes"]
    return sorted(
        (note for note in notes if note["sender_device_id"] == runtime.AGENT_DEVICE_ID),
        key=lambda note: note["sequence"],
    )


def only_session(client) -> ServerAgentSession:
    with database(client) as session:
        rows = list(session.scalars(select(ServerAgentSession)))
    assert len(rows) == 1
    return rows[0]


def turns(client, session_id: str) -> list[ServerAgentTurn]:
    with database(client) as session:
        return list(
            session.scalars(
                select(ServerAgentTurn)
                .where(ServerAgentTurn.session_id == session_id)
                .order_by(ServerAgentTurn.sequence)
            )
        )


def reply_to(client, note_id: str, message: str) -> str:
    reply_id = str(uuid.uuid4())
    response = client.post(
        f"/v1/agent-notes/{note_id}/replies",
        headers=PHONE,
        json={"reply_id": reply_id, "image": image(png_bytes(8, 6)), "message": message},
    )
    assert response.status_code == 201, response.text
    return reply_id


def put_source(client, path: str, text_value: str) -> None:
    store = client.app.state.object_store
    with database(client) as session:
        record = store.put_bytes(session, text_value.encode("utf-8"), "text/markdown")
        session.add(
            SourceFile(
                path=path,
                revision=1,
                sha256=hashlib.sha256(text_value.encode()).hexdigest(),
                object_sha256=record.sha256,
                operation_id=str(uuid.uuid4()),
                deleted=False,
                updated_at=datetime.now(UTC),
            )
        )
        session.commit()


# --- settings -------------------------------------------------------------------------------------------


def test_settings_never_return_the_key(client, fake, settings):
    empty = client.get("/v1/agent-settings", headers=PHONE)
    assert empty.status_code == 200
    assert empty.json()["configured"] is False and empty.json()["key_last4"] is None
    assert empty.json()["model"] == "claude-opus-5-5"
    assert (empty.json()["session_cap_usd"], empty.json()["day_cap_usd"]) == (2.0, 10.0)
    assert "server_agents_v1" in client.get("/v1/health").json()["capabilities"]

    saved = set_key(client, model="claude-sonnet-5-5", session_cap_usd=3.5)
    assert fake.keys == [KEY]  # checked with one call before it was saved
    assert saved["configured"] is True and saved["key_last4"] == "wxyz" and saved["key_status"] == "ok"
    assert (
        saved["model"] == "claude-sonnet-5-5"
        and saved["session_cap_usd"] == 3.5
        and saved["day_cap_usd"] == 10.0
    )
    answers = [
        saved,
        client.get("/v1/agent-settings", headers=MAC).json(),
        client.get("/v1/agent-settings/usage", headers=PHONE).json(),
    ]
    for body in answers:
        assert KEY not in json.dumps(body) and KEY[:-4] not in json.dumps(body)
    with database(client) as session:
        row = session.get(ServerAgentSettings, "library")
        assert KEY.encode() not in row.key_ciphertext and row.key_last4 == "wxyz"
        assert agents_of(client).keys.open(row.key_ciphertext) == KEY
    secret = settings.state_root / "server-agents" / "secret.key"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600 and len(secret.read_bytes()) == 32
    # Changing only the caps keeps the key; the person may lower and raise them.
    changed = client.put("/v1/agent-settings", json={"day_cap_usd": 4}, headers=PHONE).json()
    assert changed["day_cap_usd"] == 4.0 and changed["key_last4"] == "wxyz" and fake.keys == [KEY]

    assert client.delete("/v1/agent-settings", headers=PHONE).status_code == 204
    gone = client.get("/v1/agent-settings", headers=PHONE).json()
    assert gone["configured"] is False and gone["day_cap_usd"] == 10.0


def test_a_key_the_api_rejects_is_not_saved(client, fake):
    fake.retrieve_error = api_error(anthropic.AuthenticationError, 401, "authentication_error")
    refused = client.put("/v1/agent-settings", json={"api_key": OTHER_KEY}, headers=PHONE)
    assert refused.status_code == 422 and refused.json()["error_code"] == "key_rejected"
    assert "rejected" in refused.json()["detail"] and OTHER_KEY not in refused.text
    assert client.get("/v1/agent-settings", headers=PHONE).json()["configured"] is False
    fake.retrieve_error = api_error(anthropic.NotFoundError, 404, "not_found_error")
    unavailable = client.put("/v1/agent-settings", json={"api_key": OTHER_KEY}, headers=PHONE)
    assert unavailable.json()["error_code"] == "model_unavailable"
    fake.retrieve_error = anthropic.APIConnectionError(
        request=httpx2.Request("GET", "https://api.anthropic.com")
    )
    offline = client.put("/v1/agent-settings", json={"api_key": OTHER_KEY}, headers=PHONE)
    assert offline.status_code == 503 and offline.json()["error_code"] == "key_check_unavailable"
    for body in (
        {"model": "gpt-9"},
        {"session_cap_usd": 0},
        {"day_cap_usd": 1e9},
        {"api_key": "short"},
        {"api_key": "sk ant with spaces and more characters"},
    ):
        response = client.put("/v1/agent-settings", json=body, headers=PHONE)
        assert response.status_code == 422, body
    assert client.put("/v1/agent-settings", json={"unknown": 1}, headers=PHONE).status_code == 422


def test_the_agent_token_works_only_through_the_bridge(client):
    agents = agents_of(client)
    token = agents.bridge._token
    # Through the server's front door the token is refused, even though the device exists.
    assert client.get("/v1/agent-notes", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    # Through the bridge it reads what ALLOWED lists, and nothing else.
    assert agents.bridge.request("GET", "/v1/agent-notes").status == 200
    for method, path, body in (
        ("DELETE", f"/v1/agent-notes/{uuid.uuid4()}", None),
        ("GET", "/v1/agent-settings", None),
        ("POST", "/v1/operations", {"operations": [{"entity_type": "review_event"}]}),
        ("POST", "/v1/source-publications", {"proposal_decisions": [{"action": "accept"}]}),
        ("POST", f"/v1/agent-notes/handling/{uuid.uuid4()}/claim", {}),
    ):
        with pytest.raises(BridgeRefused):
            check(method, path, body)
    # The settings routes refuse the agent device even on the bridge.
    with database(client) as session:
        device = session.get(Device, runtime.AGENT_DEVICE_ID)
    assert device is not None and device.enabled


# --- sessions -------------------------------------------------------------------------------------------


def test_a_start_page_is_claimed_runs_a_tool_and_sends_a_note(client, fake):
    set_key(client)
    page = start_page(client, "Explain eigenvalues to me, with my notes.")
    # Claimed for the new session before the phone had its answer: no waker or responder takes it.
    handling = client.get(f"/v1/agent-notes/handling/{page['note_id']}", headers=MAC).json()
    record = only_session(client)
    assert record.conversation_id == f"server-agent:{record.id}" and record.state == "starting"
    assert handling["claim"]["device_id"] == runtime.AGENT_DEVICE_ID
    assert handling["claim"]["conversation_id"] == record.conversation_id

    fake.script = [
        answer(
            thinking(),
            text("Let me look."),
            tool("list_documents", {}, "toolu_list"),
            stop="tool_use",
            used=usage(400, 120, cache_write=4800),
        ),
        answer(
            tool(
                "send_note",
                {"title": "Eigenvalues", "text": "# Idea\n- A v = λ v\n- **λ** scales v"},
                "toolu_note",
            ),
            stop="tool_use",
            used=usage(60, 200, cache_read=4800, cache_write=500),
        ),
        answer(text("Sent."), used=usage(20, 10, cache_read=5400)),
    ]
    assert agents_of(client).run_pending() == 1
    assert fake.keys[-1] == KEY and not fake.script

    notes = agent_notes(client)
    assert [note["title"] for note in notes] == ["Study session started on the server", "Eigenvalues"]
    started, sent = notes
    assert started["origin"]["conversation_id"] == record.conversation_id
    assert "Claude Opus 5.5" in started["message"] and "$2.00" in started["message"]
    assert sent["origin"] == {
        "agent": "thoughts-server-agent",
        "kind": "server_agent",
        "conversation_id": record.conversation_id,
    }
    assert sent["image_width"] == 1200 and sent["image_height"] > 200

    first, second, third = fake.calls
    for call in fake.calls:
        # The stable prefix is cached: an explicit breakpoint on the system prompt, automatic caching after.
        assert call["system"][-1]["cache_control"] == {"type": "ephemeral"}
        assert call["cache_control"] == {"type": "ephemeral"}
        assert call["thinking"] == {"type": "adaptive"} and call["output_config"] == {"effort": "medium"}
        assert call["betas"] == ["server-side-fallback-2026-07-01"] and call["fallbacks"] == "default"
        assert "tool_choice" not in call and "temperature" not in call
        assert json.dumps(call["tools"], sort_keys=True) == json.dumps(first["tools"], sort_keys=True)
        assert call["system"] == first["system"]
        assert {t["name"] for t in call["tools"]} == {
            "create_proposals",
            "create_review_card",
            "document_feedback",
            "get_note",
            "knowledge_profile",
            "list_documents",
            "list_notes",
            "mental_model",
            "note_rules",
            "read_document",
            "read_source",
            "search_library",
            "send_note",
        }
    assert [t["name"] for t in first["tools"]] == sorted(t["name"] for t in first["tools"])
    assert "Explain eigenvalues to me, with my notes." in first["messages"][0]["content"][0]["text"]
    # Each request repeats the earlier ones exactly (append-only), then adds the new turns.
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert second["messages"][1]["content"][0] == thinking()  # thinking blocks go back unchanged
    result = second["messages"][2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_list"
    assert third["messages"][: len(second["messages"])] == second["messages"]

    record = only_session(client)
    assert record.state == "idle" and record.api_calls == 3
    assert (record.input_tokens, record.output_tokens) == (480, 330)
    assert (record.cache_creation_tokens, record.cache_read_tokens) == (5300, 10200)
    expected = sum(
        pricing.call_cost("claude-opus-5-5", "claude-opus-5-5", call)[0]
        for call in (
            usage(400, 120, cache_write=4800),
            usage(60, 200, cache_read=4800, cache_write=500),
            usage(20, 10, cache_read=5400),
        )
    )
    assert record.cost_micro_usd == expected
    today = client.get("/v1/agent-settings", headers=PHONE).json()["usage_today"]
    assert today["api_calls"] == 3 and today["cache_read_input_tokens"] == 10200
    assert today["cost_usd"] == pricing.usd(expected)
    sessions = client.get("/v1/agent-settings/usage", headers=PHONE).json()["sessions"]
    assert sessions[0]["session_id"] == record.id and sessions[0]["cost_usd"] == pricing.usd(expected)
    with database(client) as session:
        assert session.get(ServerAgentEvent, page["note_id"]).state == "done"


def test_pages_without_where_stay_for_the_computers(client, fake):
    set_key(client)
    start_page(client, where=None)
    start_page(client, where="computer")
    assert agents_of(client).run_pending() == 0
    with database(client) as session:
        assert session.scalar(select(sa.func.count()).select_from(ServerAgentSession)) == 0
    assert fake.calls == []


def test_without_a_key_the_person_is_told_and_a_reply_later_starts_it(client, fake):
    page = start_page(client)
    agents_of(client).run_pending()
    notes = agent_notes(client)
    assert [note["title"] for note in notes] == ["Study session not started on the server"]
    assert "Settings › Server agent" in notes[0]["message"] and fake.calls == []
    record = only_session(client)
    assert record.state == "starting" and record.stop_reason == "no_key"

    set_key(client)
    reply_to(client, notes[0]["note_id"], "I added my key")
    fake.script = [answer(text("Here is how eigenvalues work."))]
    agents_of(client).run_pending()
    first = fake.calls[0]["messages"]
    assert "Explain eigenvalues" in first[0]["content"][0]["text"]
    assert "I added my key" not in json.dumps(first)  # the pointer names the reply; get_note reads it
    assert any("reply_id" in block.get("text", "") for message in first for block in message["content"])
    titles = [note["title"] for note in agent_notes(client)]
    # The answer the agent wrote without send_note still reaches the phone.
    assert titles[-2:] == ["Study session started on the server", "Eigenvalues"]
    assert page["note_id"]


def test_a_reply_resumes_the_session_with_a_pointer(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [
        answer(tool("send_note", {"title": "Eigenvalues", "text": "A v = λ v"}), stop="tool_use"),
        answer(text("Done.")),
    ]
    agents = agents_of(client)
    agents.run_pending()
    record = only_session(client)
    before = [(turn.sequence, turn.content) for turn in turns(client, record.id)]
    sent = agent_notes(client)[-1]

    reply_id = reply_to(client, sent["note_id"], "Why is λ a scalar?")
    handling = client.get(f"/v1/agent-notes/handling/{reply_id}", headers=MAC).json()
    assert handling["claim"]["conversation_id"] == record.conversation_id

    fake.script = [
        answer(tool("get_note", {"note_id": sent["note_id"]}, "toolu_get"), stop="tool_use"),
        answer(tool("send_note", {"title": "Why a scalar", "text": "Because…"}), stop="tool_use"),
        answer(text("Answered.")),
    ]
    assert agents.run_pending() == 1
    after = turns(client, record.id)
    # Append-only: the earlier turns are exactly as they were.
    assert [(turn.sequence, turn.content) for turn in after[: len(before)]] == before
    pointer = after[len(before)]
    assert pointer.kind == "pointer" and pointer.items == [reply_id]
    assert reply_id in pointer.content[0]["text"] and "Why is λ a scalar?" not in pointer.content[0]["text"]
    got = fake.calls[-2]["messages"][-1]["content"][0]
    assert got["type"] == "tool_result" and got["tool_use_id"] == "toolu_get"
    words = got["content"][0]["text"]
    assert "Why is λ a scalar?" in words and "Reply 1" in words
    # The reply's drawing comes as an image, stored as an object of the Library and inlined for the call.
    assert got["content"][2]["type"] == "image" and got["content"][2]["source"]["type"] == "base64"
    stored = [turn for turn in after if turn.kind == "tool_results"][-2].content[0]["content"][2]
    assert stored["source"]["type"] == "thoughts_object"
    assert [note["title"] for note in agent_notes(client)][-1] == "Why a scalar"
    with database(client) as session:
        assert session.get(ServerAgentEvent, reply_id).state == "done"


def test_a_page_for_the_session_resumes_it(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [answer(text("Hello."))]
    agents_of(client).run_pending()
    record = only_session(client)
    follow = page_body("And what about eigenvectors?", where=None, conversation_id=record.conversation_id)
    follow["origin"].pop("start_session")
    assert client.post("/v1/agent-notes", json=follow, headers=PHONE).status_code == 201
    fake.script = [answer(text("Eigenvectors are…"))]
    agents_of(client).run_pending()
    assert follow["note_id"] in fake.calls[-1]["messages"][-1]["content"][0]["text"]
    assert only_session(client).api_calls == 2


def test_the_session_cap_stops_it_with_one_note(client, fake):
    set_key(client, session_cap_usd=0.05)
    page = start_page(client)
    # One call of 3,000 output tokens at $20 per million: $0.06, past the $0.05 cap.
    fake.script = [answer(tool("list_documents", {}), stop="tool_use", used=usage(100, 3000))]
    agents = agents_of(client)
    agents.run_pending()
    assert len(fake.calls) == 1
    # The first call could not spend more than the cap allowed for its output.
    assert fake.calls[0]["max_tokens"] == 2500
    record = only_session(client)
    assert record.stop_reason == "cap_session" and record.cost_micro_usd == 60_400
    capped = [note for note in agent_notes(client) if note["title"] == "Study session paused: spending cap"]
    assert (
        len(capped) == 1
        and "$0.05" in capped[0]["message"]
        and "Settings › Server agent" in capped[0]["message"]
    )
    # Another reply while still at the cap: no call, no second note.
    reply_to(client, capped[0]["note_id"], "go on")
    agents.run_pending()
    assert len(fake.calls) == 1
    assert len([n for n in agent_notes(client) if n["title"] == "Study session paused: spending cap"]) == 1
    # Raised: the next reply goes on.
    set_key(client, session_cap_usd=1)
    reply_to(client, capped[0]["note_id"], "go on now")
    fake.script = [answer(text("Going on."))]
    agents.run_pending()
    assert len(fake.calls) == 2 and only_session(client).stop_reason is None
    assert page["note_id"]


def test_the_day_cap_counts_every_session_of_the_day(client, fake):
    set_key(client, day_cap_usd=0.05)
    with database(client) as session:
        session.add(
            ServerAgentUsageDay(
                day=runtime.today(),
                api_calls=9,
                input_tokens=0,
                output_tokens=0,
                cache_creation_tokens=0,
                cache_read_tokens=0,
                cost_micro_usd=50_000,
            )
        )
        session.commit()
    start_page(client)
    agents_of(client).run_pending()
    assert fake.calls == []
    notes = agent_notes(client)
    assert [note["title"] for note in notes] == ["Study session not started on the server"]
    assert "day cap of $0.05" in notes[0]["message"]


def test_a_refused_key_stops_the_session_and_is_said_once(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [api_error(anthropic.AuthenticationError, 401, "authentication_error")]
    agents = agents_of(client)
    agents.run_pending()
    assert client.get("/v1/agent-settings", headers=PHONE).json()["key_status"] == "rejected"
    refused = [note for note in agent_notes(client) if "refused your API key" in (note["message"] or "")]
    assert len(refused) == 1 and "…wxyz" in refused[0]["message"]
    start_page(client, "Another question")
    agents.run_pending()
    assert len(fake.calls) == 1  # no call with a refused key
    assert len([n for n in agent_notes(client) if "refused your API key" in (n["message"] or "")]) == 1
    # A new key is checked, saved, and the next session runs.
    set_key(client, OTHER_KEY)
    start_page(client, "Third question")
    fake.script = [answer(text("Fine."))]
    agents.run_pending()
    assert fake.keys[-1] == OTHER_KEY and len(fake.calls) == 2


def test_rate_limits_are_retried_with_bounded_backoff(client, fake):
    set_key(client)
    start_page(client)
    delays = []
    agents = agents_of(client)
    agents.sleep = delays.append
    fake.script = [
        api_error(anthropic.RateLimitError, 429, "rate_limit_error", {"retry-after": "7"}),
        api_error(anthropic.OverloadedError, 529, "overloaded_error"),
        answer(text("Here.")),
    ]
    agents.run_pending()
    assert delays[0] == 7.0 and 2.0 <= delays[1] <= 5.0
    assert only_session(client).api_calls == 1
    # Always busy: RETRIES retries, then the event waits; after EVENT_ATTEMPTS the person is told.
    start_page(client, "Second")
    delays.clear()
    fake.script = [api_error(anthropic.RateLimitError, 429, "rate_limit_error")] * (runtime.RETRIES + 1)
    agents.run_pending()
    assert len(delays) == runtime.RETRIES and max(delays) <= runtime.RETRY_MAX_SECONDS
    with database(client) as session:
        waiting = session.scalars(select(ServerAgentEvent).where(ServerAgentEvent.state == "pending")).all()
        assert len(waiting) == 1 and waiting[0].attempts == 1 and waiting[0].not_before is not None


def test_refusals_and_cut_tool_calls_never_run_tools(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [
        # Cut at max_tokens with a tool call: it is not run, the agent is told.
        answer(tool("send_note", {"title": "Half", "text": "cut"}, "toolu_cut"), stop="max_tokens"),
        # A refusal: nothing of the turn runs, and it is not sent back.
        answer(
            tool("send_note", {"title": "Refused", "text": "no"}, "toolu_refused"),
            stop="refusal",
            details={"category": "cyber"},
        ),
    ]
    agents_of(client).run_pending()
    titles = [note["title"] for note in agent_notes(client)]
    assert "Half" not in titles and "Refused" not in titles
    assert titles[-1] == "Study session: Claude declined"
    second = fake.calls[1]["messages"]
    assert (
        second[-1]["content"][0]["tool_use_id"] == "toolu_cut"
        and second[-1]["content"][0]["is_error"] is True
    )
    record = only_session(client)
    refused = [turn for turn in turns(client, record.id) if turn.stop_reason == "refusal"]
    assert len(refused) == 1 and refused[0].replay is False
    # The next reply continues without the refused turn.
    reply_to(client, agent_notes(client)[-1]["note_id"], "Then just define it")
    fake.script = [answer(text("Defined."))]
    agents_of(client).run_pending()
    assert "toolu_refused" not in json.dumps(fake.calls[-1]["messages"])


def test_a_fallback_turn_echoes_only_its_text_before_the_switch(client, fake):
    set_key(client)
    start_page(client)
    switched = answer(
        thinking(),
        text("Partial"),
        tool("list_documents", {}, "toolu_before"),
        {"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-5"}},
        thinking(),
        tool("list_notes", {}, "toolu_after"),
        stop="tool_use",
        model="claude-opus-5",
        used=usage(
            10,
            10,
            iterations=[
                {"type": "message", "model": "claude-opus-5-5", **usage(1000, 100)},
                {"type": "fallback_message", "model": "claude-opus-5", **usage(1000, 200)},
            ],
        ),
    )
    fake.script = [switched, answer(text("ok"))]
    agents_of(client).run_pending()
    sent_back = fake.calls[1]["messages"]
    assistant = sent_back[1]["content"]
    assert [block["type"] for block in assistant] == ["text", "thinking", "tool_use"]
    assert assistant[2]["id"] == "toolu_after"
    assert [block["tool_use_id"] for block in sent_back[2]["content"]] == ["toolu_after"]
    # Each iteration is priced as the model that ran it (the second call: the default usage, 100 in, 50 out).
    record = only_session(client)
    assert record.input_tokens == 2000 + 100 and record.output_tokens == 300 + 50
    assert record.cost_micro_usd == (1000 * 4 + 100 * 20) + (1000 * 5 + 200 * 25) + (100 * 4 + 50 * 20)


def test_a_long_session_restarts_from_a_summary_without_changing_turns(client, fake, monkeypatch):
    monkeypatch.setattr(runtime, "SUMMARY_AT_PROMPT_TOKENS", 1000)
    set_key(client)
    start_page(client)
    fake.script = [answer(text("Hello."), used=usage(900, 200))]
    agents_of(client).run_pending()
    record = only_session(client)
    before = [(turn.sequence, turn.content) for turn in turns(client, record.id)]
    reply_to(client, agent_notes(client)[-1]["note_id"], "more")
    fake.script = [
        answer(text("Summary: the person studies eigenvalues."), used=usage(1200, 50)),
        answer(text("More about eigenvalues.")),
    ]
    agents_of(client).run_pending()
    summary_call, next_call = fake.calls[-2:]
    assert "summary" in summary_call["messages"][-1]["content"][0]["text"]
    assert len(next_call["messages"]) == 1  # the new epoch starts from the summary
    assert "the person studies eigenvalues" in next_call["messages"][0]["content"][0]["text"]
    after = turns(client, record.id)
    assert [(turn.sequence, turn.content) for turn in after[: len(before)]] == before
    assert only_session(client).epoch == 1


def test_proposals_and_review_cards_go_through_thoughts_cli(client, fake):
    path = "docs-notes/markdown/source/eigen.md"
    put_source(client, path, "# Eigenvalues\n\nAn eigenvalue scales.\n\nMore text here.\n")
    set_key(client)
    start_page(client, "Improve my eigenvalue note.")

    def propose(params):
        result = params["messages"][-1]["content"][0]["content"][0]["text"]
        digest = result.split("source_sha256 ")[1].split(")")[0]
        return answer(
            tool(
                "create_proposals",
                {
                    "source": path,
                    "expected_source_sha256": digest,
                    "proposals": [
                        {
                            "start_line": 3,
                            "end_line": 4,
                            "replacement": "An eigenvalue λ scales its eigenvector.\n",
                            "explanation": "Name the symbol.",
                        }
                    ],
                },
                "toolu_propose",
            ),
            stop="tool_use",
        )

    fake.script = [
        answer(tool("read_source", {"source": path}, "toolu_read"), stop="tool_use"),
        propose,
        answer(text("Proposed.")),
    ]
    agents_of(client).run_pending()
    read = fake.calls[1]["messages"][-1]["content"][0]["content"][0]["text"]
    assert "    3| An eigenvalue scales." in read
    created = fake.calls[2]["messages"][-1]["content"][0]
    assert "is_error" not in created, created
    assert "pending proposal" in created["content"][0]["text"]
    source = client.get(f"/v1/sources/{path}", headers=MAC).json()
    assert source["revision"] == 2
    with database(client) as session:
        published = session.get(SourceFile, path)
        content = client.app.state.object_store.path(published.object_sha256).read_text()
    assert "An eigenvalue λ scales its eigenvector." in content and "thoughts:agent-proposal" in content
    assert only_session(client).id in content  # the session is the proposal's conversation


# --- Libraries ------------------------------------------------------------------------------------------


@pytest.fixture
def two_libraries(settings: Settings, tmp_path: Path):
    registry = tmp_path / "libraries.json"
    registry.write_text(
        json.dumps(
            {
                "libraries": [
                    {
                        "id": "second",
                        "name": "Second",
                        "root": str(tmp_path / "libraries" / "second"),
                        "database_url": f"sqlite:///{tmp_path / 'libraries' / 'second' / 'library.db'}",
                    }
                ]
            }
        )
    )
    from dataclasses import replace

    libraries = all_library_settings(replace(settings, docs_root=settings.worktree_root), registry)
    other = libraries[1]
    other.ensure_directories()
    database_b = Database(other.database_url)
    database_b.create_schema()
    with database_b.session_factory() as session:
        create_device(session, "second-phone", "Second phone", "second-library-token-" + "x" * 32)
    database_b.close()
    return libraries


def test_another_librarys_data_is_never_reachable(two_libraries, fake):
    second = {"Authorization": "Bearer second-library-token-" + "x" * 32}
    with TestClient(LibraryRouter(two_libraries, refresh_seconds=0)) as router:
        default_app, second_app = router.app.apps["default"], router.app.apps["second"]
        for app in (default_app, second_app):
            app.state.server_agents.client_factory = fake.factory
        # The default Library's person has notes and documents; the second Library's person starts a session.
        router.post(
            "/v1/agent-notes",
            headers=PHONE,
            json={"note_id": str(uuid.uuid4()), "title": "Private to the first", "image": image(png_bytes())},
        )
        first_documents = publish_reading(SimpleNamespace(app=default_app, get=router.get))
        assert [d["name"] for d in first_documents] == ["First document", "Second document"]
        assert (
            router.put("/v1/agent-settings", json={"api_key": OTHER_KEY}, headers=second).status_code == 200
        )
        assert router.get("/v1/agent-settings", headers=PHONE).json()["configured"] is False
        page = page_body("What notes do I have?")
        assert router.post("/v1/agent-notes", json=page, headers=second).status_code == 201
        fake.script = [
            answer(tool("list_notes", {}, "toolu_notes"), stop="tool_use"),
            answer(
                tool("search_library", {"query": "eigenvector"}, "toolu_search"),
                tool("list_documents", {}, "toolu_list"),
                tool("read_source", {"source": "docs-reading/tex/source/a.tex"}, "toolu_read"),
                tool("read_document", {"document_id": first_documents[0]["document_id"]}, "toolu_doc"),
                stop="tool_use",
            ),
            answer(text("You have none.")),
        ]
        assert default_app.state.server_agents.run_pending() == 0
        assert second_app.state.server_agents.run_pending() == 1
        listed = fake.calls[1]["messages"][-1]["content"][0]["content"][0]["text"]
        assert "Study session started" in listed
        # Nothing of the first Library reached the second Library's agent, in any request.
        assert "Private to the first" not in json.dumps(fake.calls)
        assert "eigenvector." not in json.dumps(fake.calls) and "First document" not in json.dumps(fake.calls)
        searched, listed_documents, read, document = fake.calls[2]["messages"][-1]["content"]
        assert searched["content"][0]["text"].startswith("0 document(s)")
        assert listed_documents["content"][0]["text"].startswith("0 document(s)")
        assert read["is_error"] and document["is_error"]
        # The second Library's agent token works nowhere outside its bridge, not in the first Library either.
        token = second_app.state.server_agents.bridge._token
        assert router.get("/v1/agent-notes", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        with default_app.state.database.session_factory() as session:
            assert session.scalar(select(sa.func.count()).select_from(ServerAgentSession)) == 0
            assert not session.scalars(
                select(AgentNote).where(AgentNote.sender_device_id == runtime.AGENT_DEVICE_ID)
            ).all()
        assert fake.keys == [OTHER_KEY] * 2


# --- pricing --------------------------------------------------------------------------------------------


def test_usage_is_priced_with_cache_writes_and_reads():
    # Opus 5.5: $4 in, $20 out, cache writes 1.25 x $4, cache reads $0.20 per million tokens.
    cost, tokens = pricing.call_cost(
        "claude-opus-5-5", "claude-opus-5-5", usage(1000, 2000, cache_write=10_000, cache_read=50_000)
    )
    assert cost == 1000 * 4 + 2000 * 20 + 10_000 * 5 + 50_000 * 0.2 == 104_000
    assert tokens.prompt == 61_000
    assert (
        pricing.call_cost("claude-sonnet-5-5", None, usage(1000, 1000, 1000, 1000))[0]
        == 2000 + 10000 + 2500 + 200
    )
    # Haiku 5.5 by the prompt's size: up to 100K prompt tokens the first rates, above them the second.
    small = pricing.call_cost("claude-haiku-5-5", None, usage(100_000, 1000))[0]
    large = pricing.call_cost("claude-haiku-5-5", None, usage(100_001, 1000))[0]
    assert small == 10_000 + 500 and large == 50_001 + 2500
    # A model the table does not know is priced at the highest rates.
    assert pricing.call_cost("claude-opus-5-5", "claude-unknown", usage(1000, 0))[0] == 5000
    # Rounded up to a whole micro-dollar.
    assert pricing.call_cost("claude-haiku-5-5", None, usage(1, 0))[0] == 1
    assert pricing.output_tokens_affordable("claude-opus-5-5", 0, 50_000) == 2500
    assert pricing.output_tokens_affordable("claude-opus-5-5", 10_000, 50_000, cold=True) == 0


def test_migration_0042_adds_and_drops_the_tables(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("THOUGHTS_DATABASE_URL", url)
    engine = sa.create_engine(url)
    tables = (
        "server_agent_settings",
        "server_agent_cursors",
        "server_agent_sessions",
        "server_agent_turns",
        "server_agent_events",
        "server_agent_usage_days",
    )
    try:
        Base.metadata.create_all(engine)
        config = alembic_config(url)
        command.stamp(config, "0042_server_agents")
        command.downgrade(config, "0041_restore_build_inputs")
        assert not set(tables) & set(sa.inspect(engine).get_table_names())
        command.upgrade(config, "0042_server_agents")
        for table in tables:
            columns = {column["name"] for column in sa.inspect(engine).get_columns(table)}
            assert columns == set(Base.metadata.tables[table].columns.keys()), table
    finally:
        engine.dispose()


# --- reading the Library, restarts, the worker ----------------------------------------------------------


@pytest.fixture
def projects_client(settings, fake):
    from dataclasses import replace

    with TestClient(create_app(replace(settings, docs_root=settings.worktree_root))) as active:
        agents = active.app.state.server_agents
        agents.client_factory = fake.factory
        agents.sleep = lambda _seconds: None
        yield active


def publish_reading(client) -> list[dict]:
    from test_library_projects import publish_document_project

    with database(client) as session:
        publish_document_project(session, client.app.state.object_store)
    put_source(
        client,
        "docs-reading/tex/source/a.tex",
        "\\section{Eigenvalues}\nAn eigenvalue scales its eigenvector.\n\\input{more}\n",
    )
    put_source(client, "docs-reading/more.tex", "Included: the spectrum.\n")  # where the connector looks
    return client.get("/v1/library/projects", headers=MAC).json()["projects"][0]["documents"]


def tool_texts(call: dict) -> list[str]:
    return [
        result["content"][0]["text"]
        for result in call["messages"][-1]["content"]
        if result.get("type") == "tool_result"
    ]


def test_the_tools_read_the_librarys_documents(projects_client, fake):
    client = projects_client
    documents = publish_reading(client)
    first = next(d for d in documents if d["name"] == "First document")
    set_key(client)
    start_page(client, "What do my notes say about eigenvalues?")
    fake.script = [
        answer(
            tool("list_documents", {}),
            tool("search_library", {"query": "eigenvector scales"}),
            stop="tool_use",
        ),
        answer(
            tool("read_document", {"document_id": first["document_id"]}),
            tool("knowledge_profile", {"topic": "eigenvalues"}),
            tool("document_feedback", {"document_id": first["document_id"]}),
            stop="tool_use",
        ),
        answer(text("Your notes say an eigenvalue scales its eigenvector.")),
    ]
    agents_of(client).run_pending()
    listed, searched = tool_texts(fake.calls[1])
    assert "[reading] First document (tex, file reading_a.pdf" in listed and "Second document" in listed
    assert "First document" in searched and "An eigenvalue scales its eigenvector." in searched
    read, profile, feedback = tool_texts(fake.calls[2])
    assert "An eigenvalue scales its eigenvector." in read and "Included: the spectrum." in read
    assert json.loads(profile)["topic"] == "eigenvalues" and "0 liked" in feedback
    assert not any(result.get("is_error") for result in fake.calls[2]["messages"][-1]["content"])


def test_a_wake_cut_short_runs_its_tools_once_after_a_restart(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [answer(text("Hello."))]
    agents = agents_of(client)
    agents.run_pending()
    record = only_session(client)
    sent = agent_notes(client)[-1]
    reply_id = reply_to(client, sent["note_id"], "Show me an example")
    # As if the server stopped after the API answered with a tool call, before the tool ran.
    note_call = tool("send_note", {"title": "Example", "text": "A = [[2, 0], [0, 3]]"}, "toolu_restart")
    with database(client) as session:
        session.add(
            ServerAgentTurn(
                session_id=record.id,
                epoch=0,
                role="user",
                kind="pointer",
                content=[text(f"[Thoughts server] reply {reply_id}")],
                items=[reply_id],
            )
        )
        session.add(
            ServerAgentTurn(
                session_id=record.id,
                epoch=0,
                role="assistant",
                kind="assistant",
                content=[note_call],
                stop_reason="tool_use",
                cost_micro_usd=0,
            )
        )
        session.get(ServerAgentEvent, reply_id).state = "running"
        session.commit()
    fake.script = [answer(text("Sent the example."))]
    agents.run_pending()
    titles = [note["title"] for note in agent_notes(client)]
    assert titles.count("Example") == 1
    call = fake.calls[-1]["messages"]
    assert call[-1]["content"][0]["tool_use_id"] == "toolu_restart"
    assert [turn.kind for turn in turns(client, record.id)].count("pointer") == 1
    # Running the same tool call again finds the note it sent: same note id, no second note.
    from thoughts_server.server_agents.tools import execute

    context = agents._context(record.id)
    context.tool_use_id = "toolu_restart"
    again = execute("send_note", {"title": "Example", "text": "A = [[2, 0], [0, 3]]"}, context)
    assert not again.is_error and [n["title"] for n in agent_notes(client)].count("Example") == 1


def test_a_key_the_secret_cannot_open_is_reported(client, fake, settings):
    set_key(client)
    (settings.state_root / "server-agents" / "secret.key").write_bytes(b"\0" * 32)
    agents_of(client).keys._secret = None
    start_page(client)
    agents_of(client).run_pending()
    assert fake.calls == []
    assert "Enter your key again" in agent_notes(client)[-1]["message"]


def test_server_agents_can_be_turned_off(settings, fake):
    from dataclasses import replace

    with TestClient(create_app(replace(settings, server_agents_enabled=False))) as client:
        assert "server_agents_v1" not in client.get("/v1/health").json()["capabilities"]
        assert client.get("/v1/agent-settings", headers=PHONE).json()["available"] is False
        refused = client.put("/v1/agent-settings", json={"api_key": KEY}, headers=PHONE)
        assert refused.status_code == 503 and refused.json()["error_code"] == "server_agents_unavailable"
        start_page(client)
        with database(client) as session:
            assert session.scalar(select(sa.func.count()).select_from(ServerAgentSession)) == 0


def test_the_worker_thread_answers_a_page_by_itself(settings, fake, monkeypatch):
    import time

    monkeypatch.setattr(runtime, "START_WORKER", True)
    fake.script = [
        answer(tool("send_note", {"title": "From the worker", "text": "Hello"}), stop="tool_use"),
        answer(text("Done.")),
    ]
    with TestClient(create_app(settings)) as client:
        agents_of(client).client_factory = fake.factory
        set_key(client)
        start_page(client)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if any(note["title"] == "From the worker" for note in agent_notes(client)):
                break
            time.sleep(0.05)
        assert [note["title"] for note in agent_notes(client)] == [
            "Study session started on the server",
            "From the worker",
        ]
    # The application stopped with its worker.
    assert not agents_of(client)._thread.is_alive()


def test_billing_and_request_errors_stop_the_wake_with_a_note(client, fake):
    set_key(client)
    start_page(client)
    fake.script = [api_error(anthropic.PaymentRequiredError, 402, "billing_error")]
    agents = agents_of(client)
    agents.run_pending()
    notes = agent_notes(client)
    assert "could not pay" in notes[-1]["message"] and only_session(client).stop_reason == "billing"
    # The key itself is fine: it is not marked refused.
    assert client.get("/v1/agent-settings", headers=PHONE).json()["key_status"] == "ok"
    reply_to(client, notes[-1]["note_id"], "try again")
    fake.script = [api_error(anthropic.BadRequestError, 400, "invalid_request_error")]
    agents.run_pending()
    assert "invalid_request_error" in agent_notes(client)[-1]["message"]
    assert only_session(client).stop_reason == "error"


def test_the_bridge_lets_thoughts_cli_create_cards_only():
    card = {
        "entity_type": "review_card",
        "base_revision": 0,
        "payload": {"source_authority": "client-v1", "status": "approved", "source_change": {"path": "x"}},
    }
    check("POST", "/v1/operations", {"operations": [card]})
    for changed in (
        {**card, "base_revision": 3},
        {**card, "payload": {**card["payload"], "delete_source": True}},
        {**card, "payload": {**card["payload"], "status": "retired"}},
        {**card, "entity_type": "review_event"},
    ):
        with pytest.raises(BridgeRefused):
            check("POST", "/v1/operations", {"operations": [changed]})
    check("POST", "/v1/source-publications", {"mutations": []})
    check("GET", "/v1/sources/docs-x/tex/source/a.tex?revision=2")
    with pytest.raises(BridgeRefused):
        check("POST", "/v1/library/projects", {"action": "remove_document"})


def test_a_server_agent_sees_every_photo_of_a_reply():
    """A reply with several photos (agent_note_reply_photo_lists_v1) shows them all, in order; one from before
    photos lists shows its one photo."""
    from thoughts_server.server_agents.tools import photos_phrase, reply_photo_urls

    several = {"reply_id": "r1", "photo": {"url": "/v1/agent-notes/replies/r1/photo"}, "photos": [
        {"url": "/v1/agent-notes/replies/r1/photo"}, {"url": "/v1/agent-notes/replies/r1/photos/1"}]}
    assert reply_photo_urls(several) == [
        "/v1/agent-notes/replies/r1/photo", "/v1/agent-notes/replies/r1/photos/1"
    ]
    assert photos_phrase(several) == ", with 2 photos"
    older = {"reply_id": "r2", "photo": {"url": "/v1/agent-notes/replies/r2/photo"}}
    assert reply_photo_urls(older) == ["/v1/agent-notes/replies/r2/photo"]
    assert photos_phrase(older) == ", with a photo"
    assert reply_photo_urls({"reply_id": "r3", "photo": None, "photos": []}) == []
    assert photos_phrase({"reply_id": "r3"}) == ""

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""/v1/agent-settings: a person's server agent settings and spending (protocol/server-agents.md).

Any device or web session of the Library may read and change them (the Library is the person's); the
server agent's own device may not. The API key goes in only: no answer ever carries it, only its last four
characters. A new key is checked with one free call (models.retrieve of the chosen model) before it is
saved, and a key the Claude API refuses is not saved.
"""

from __future__ import annotations

import re
from datetime import timedelta

from fastapi import Depends, FastAPI, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from ..agent_notes import rfc3339
from ..models import Device, ServerAgentSession, ServerAgentSettings, ServerAgentUsageDay
from . import pricing
from .keys import last4
from .runtime import (
    AGENT_DEVICE_ID,
    DEFAULT_DAY_CAP,
    DEFAULT_SESSION_CAP,
    PROVIDER,
    SETTINGS_ID,
    ServerAgents,
    today,
    utc_now,
)

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{20,300}$")
SESSION_CAP_RANGE = (0.05, 500.0)
DAY_CAP_RANGE = (0.05, 2000.0)
USAGE_DAYS = 31
USAGE_SESSIONS = 50


class AgentSettingsUpdate(BaseModel):
    """PUT /v1/agent-settings: every field optional; only what is given changes."""

    model_config = ConfigDict(extra="forbid")

    api_key: str | None = None
    model: str | None = None
    session_cap_usd: float | None = None
    day_cap_usd: float | None = None


def refusal(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"detail": detail, "error_code": code},
        headers={"Cache-Control": "no-store"},
    )


def usage_record(day: ServerAgentUsageDay | None, name: str) -> dict:
    return {
        "day": name,
        "cost_usd": pricing.usd(day.cost_micro_usd if day else 0),
        "api_calls": day.api_calls if day else 0,
        "input_tokens": day.input_tokens if day else 0,
        "output_tokens": day.output_tokens if day else 0,
        "cache_creation_input_tokens": day.cache_creation_tokens if day else 0,
        "cache_read_input_tokens": day.cache_read_tokens if day else 0,
    }


def settings_record(
    agents: ServerAgents, row: ServerAgentSettings | None, day: ServerAgentUsageDay | None
) -> dict:
    return {
        "provider": PROVIDER,
        "available": agents.enabled,
        "configured": bool(row is not None and row.key_ciphertext),
        "key_last4": row.key_last4 if row is not None and row.key_ciphertext else None,
        "key_status": row.key_status if row is not None and row.key_ciphertext else None,
        "key_checked_at": rfc3339(row.key_checked_at) if row is not None and row.key_ciphertext else None,
        "model": row.model if row is not None else pricing.DEFAULT_MODEL,
        "session_cap_usd": pricing.usd(row.session_cap_micro_usd if row is not None else DEFAULT_SESSION_CAP),
        "day_cap_usd": pricing.usd(row.day_cap_micro_usd if row is not None else DEFAULT_DAY_CAP),
        "defaults": {
            "model": pricing.DEFAULT_MODEL,
            "session_cap_usd": pricing.usd(DEFAULT_SESSION_CAP),
            "day_cap_usd": pricing.usd(DEFAULT_DAY_CAP),
        },
        "models": pricing.model_list(),
        "usage_today": usage_record(day, today()),
    }


def session_record(row: ServerAgentSession) -> dict:
    return {
        "session_id": row.id,
        "conversation_id": row.conversation_id,
        "title": row.title,
        "state": row.state,
        "stop_reason": row.stop_reason,
        "model": row.model,
        "page_note_id": row.page_note_id,
        "created_at": rfc3339(row.created_at),
        "last_active_at": rfc3339(row.last_active_at),
        "cost_usd": pricing.usd(row.cost_micro_usd),
        "api_calls": row.api_calls,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_creation_input_tokens": row.cache_creation_tokens,
        "cache_read_input_tokens": row.cache_read_tokens,
    }


def check_key(agents: ServerAgents, api_key: str, model: str) -> JSONResponse | None:
    """One free call with the new key; None when the Claude API accepts it."""
    import anthropic

    try:
        agents.client_factory(api_key).models.retrieve(model_id=model)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as error:
        return refusal(
            422,
            "key_rejected",
            f"The Claude API rejected this API key ({error.status_code} "
            f"{getattr(error, 'type', '') or 'authentication_error'}); nothing was saved.",
        )
    except anthropic.NotFoundError:
        return refusal(
            422,
            "model_unavailable",
            f"The key works, but {model} is not available to its Anthropic "
            "organization; choose another model. Nothing was saved.",
        )
    except anthropic.RateLimitError:
        return None  # a rate limit comes after the key was accepted
    except (anthropic.APIConnectionError, anthropic.APIStatusError) as error:
        return refusal(
            503,
            "key_check_unavailable",
            "The server could not reach the Claude API to check the key "
            f"({type(error).__name__}); nothing was saved. Try again.",
        )
    return None


def register_server_agent_routes(app: FastAPI, agents: ServerAgents, current_device) -> None:
    def person(device: Device) -> JSONResponse | None:
        if device.id == AGENT_DEVICE_ID:
            return refusal(403, "forbidden", "The server agent cannot read or change its own settings.")
        return None

    def current(session) -> tuple[ServerAgentSettings | None, ServerAgentUsageDay | None]:
        return session.get(ServerAgentSettings, SETTINGS_ID), session.get(ServerAgentUsageDay, today())

    @app.get(
        "/v1/agent-settings",
        tags=["server-agents"],
        description="The person's server agent settings: provider, the key's last 4 characters and state, "
        "model, caps and today's spending; never the key (protocol/server-agents.md).",
    )
    def get_agent_settings(device: Device = Depends(current_device)) -> Response:  # noqa: B008
        if (refused := person(device)) is not None:
            return refused
        with agents.session_factory() as session:
            row, day = current(session)
            return JSONResponse(settings_record(agents, row, day), headers={"Cache-Control": "no-store"})

    @app.put(
        "/v1/agent-settings",
        tags=["server-agents"],
        description="Set the API key (checked with the Claude API first), the model and the caps in USD; "
        "fields left out stay as they are.",
    )
    def put_agent_settings(body: AgentSettingsUpdate, device: Device = Depends(current_device)) -> Response:  # noqa: B008
        if (refused := person(device)) is not None:
            return refused
        if not agents.enabled:
            return refusal(
                503, "server_agents_unavailable", "Server agents are not available on this server."
            )
        if body.model is not None and body.model not in pricing.MODELS:
            return refusal(
                422, "invalid_agent_settings", "model must be one of " + ", ".join(pricing.MODELS) + "."
            )
        for value, name, (low, high) in (
            (body.session_cap_usd, "session_cap_usd", SESSION_CAP_RANGE),
            (body.day_cap_usd, "day_cap_usd", DAY_CAP_RANGE),
        ):
            if value is not None and not low <= value <= high:
                return refusal(422, "invalid_agent_settings", f"{name} must be from {low} to {high} USD.")
        key = body.api_key.strip() if body.api_key is not None else None
        if key is not None and not KEY_PATTERN.fullmatch(key):
            return refusal(
                422,
                "invalid_agent_settings",
                "api_key must be an Anthropic API key (letters, digits, '-' and '_', as the Console "
                "shows it).",
            )
        with agents.session_factory() as session:
            row, _day = current(session)
            model = body.model or (row.model if row is not None else pricing.DEFAULT_MODEL)
        if key is not None and (problem := check_key(agents, key, model)) is not None:
            return problem
        now = utc_now()
        with agents.session_factory() as session:
            row, day = current(session)
            if row is None:
                row = ServerAgentSettings(
                    id=SETTINGS_ID,
                    provider=PROVIDER,
                    model=pricing.DEFAULT_MODEL,
                    session_cap_micro_usd=DEFAULT_SESSION_CAP,
                    day_cap_micro_usd=DEFAULT_DAY_CAP,
                    created_at=now,
                )
                session.add(row)
            if key is not None:
                row.key_ciphertext = agents.keys.seal(key)
                row.key_last4 = last4(key)
                row.key_status = "ok"
                row.key_checked_at = now
                row.key_notice_at = None
            if body.model is not None:
                row.model = body.model
            if body.session_cap_usd is not None:
                row.session_cap_micro_usd = pricing.micro(body.session_cap_usd)
            if body.day_cap_usd is not None:
                row.day_cap_micro_usd = pricing.micro(body.day_cap_usd)
            row.updated_at = now
            row.updated_by_device_id = device.id
            session.commit()
            answer = settings_record(agents, row, day)
        agents.wake()
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    @app.delete(
        "/v1/agent-settings",
        status_code=204,
        tags=["server-agents"],
        description="Forget the API key and the settings (back to the defaults); spending records stay.",
    )
    def delete_agent_settings(device: Device = Depends(current_device)) -> Response:  # noqa: B008
        if (refused := person(device)) is not None:
            return refused
        with agents.session_factory() as session:
            row = session.get(ServerAgentSettings, SETTINGS_ID)
            if row is not None:
                session.delete(row)
                session.commit()
        return Response(status_code=204)

    @app.get(
        "/v1/agent-settings/usage",
        tags=["server-agents"],
        description="Spending per UTC day (newest first) and the latest sessions with their costs.",
    )
    def agent_usage(
        days: int = Query(default=7, ge=1, le=USAGE_DAYS),
        device: Device = Depends(current_device),  # noqa: B008
    ) -> Response:
        if (refused := person(device)) is not None:
            return refused
        now = utc_now()
        names = [today(now - timedelta(days=offset)) for offset in range(days)]
        with agents.session_factory() as session:
            stored = {
                row.day: row
                for row in session.scalars(
                    select(ServerAgentUsageDay).where(ServerAgentUsageDay.day.in_(names))
                )
            }
            sessions = list(
                session.scalars(
                    select(ServerAgentSession)
                    .order_by(ServerAgentSession.last_active_at.desc())
                    .limit(USAGE_SESSIONS)
                )
            )
            row = session.get(ServerAgentSettings, SETTINGS_ID)
            return JSONResponse(
                {
                    "days": [usage_record(stored.get(name), name) for name in names],
                    "sessions": [session_record(value) for value in sessions],
                    "session_cap_usd": pricing.usd(row.session_cap_micro_usd if row else DEFAULT_SESSION_CAP),
                    "day_cap_usd": pricing.usd(row.day_cap_micro_usd if row else DEFAULT_DAY_CAP),
                },
                headers={"Cache-Control": "no-store"},
            )

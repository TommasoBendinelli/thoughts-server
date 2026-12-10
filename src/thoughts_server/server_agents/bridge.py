# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The Library's own HTTP API, called in-process by its server agents as the Library's agent device.

Every tool of a server agent reads and writes through this bridge: an ``httpx`` client whose transport is
the Library's own ASGI application (``create_app``), never the Library router and never a socket. A request
therefore reaches exactly that Library, with the routes, checks and limits every client gets, and is
logged with the agent device as its device. The agent device's bearer token is made at each start, kept in
this process's memory only, and accepted only on requests that came through this bridge (the scope key
``SCOPE_KEY``, which no outside request can set): a copied token is refused elsewhere.

``ALLOWED`` lists what the agents may do (as the Fedora connector's list): read the catalogue, sources,
objects, projections and agent notes; send notes; publish a source into which thoughts-cli wrote pending
proposals (never a decision); create review cards with their source markers. Nothing else: no deletion,
no decision about the person's text, no settings, no other Library.

Calls come from the agents' worker thread and run on the server's event loop
(``asyncio.run_coroutine_threadsafe``), where the application runs.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass

import httpx

SCOPE_KEY = "thoughts.server_agent"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
BASE_URL = "http://library.internal"
REQUEST_SECONDS = 300.0

ALLOWED = [
    (method, re.compile(f"^{pattern}$"))
    for method, pattern in (
        ("GET", r"/v1/health"),
        ("GET", r"/v1/library/projects"),
        ("GET", r"/v1/sources"),
        ("GET", r"/v1/sources/[^?#]+"),
        ("GET", r"/v1/objects/[0-9a-f]{64}"),
        ("HEAD", r"/v1/objects/[0-9a-f]{64}"),
        ("GET", r"/v1/projections"),
        ("GET", r"/v1/pdf-anchors"),
        ("GET", r"/v1/agent-notes"),
        ("GET", f"/v1/agent-notes/{UUID}"),
        ("GET", f"/v1/agent-notes/{UUID}/image"),
        ("GET", r"/v1/agent-notes/replies/[A-Za-z0-9_-]{1,128}/image"),
        ("GET", r"/v1/agent-notes/replies/[A-Za-z0-9_-]{1,128}/photo"),
        ("GET", r"/v1/agent-notes/replies/[A-Za-z0-9_-]{1,128}/photos/[0-9]{1,2}"),
        ("GET", r"/v1/agent-notes/rules"),
        ("GET", r"/v1/mental-model"),
        ("POST", r"/v1/agent-notes"),
        # thoughts-cli: create_proposals and create_review_card.
        ("GET", r"/v1/device-sequence"),
        ("POST", r"/v1/objects"),
        ("POST", r"/v1/source-publications"),
        ("POST", r"/v1/render-checks"),
        ("POST", r"/v1/operations"),
    )
]


class BridgeRefused(Exception):
    """A request the server agents may not make (not in ALLOWED, or a body it refuses)."""


@dataclass
class BridgeResponse:
    status: int
    headers: dict[str, str]
    content: bytes

    def json(self):
        return json.loads(self.content.decode("utf-8"))


def check(method: str, path: str, body=None) -> None:
    route = path.split("?", 1)[0]
    if not any(method == allowed and pattern.match(route) for allowed, pattern in ALLOWED):
        raise BridgeRefused(f"{method} {route} is not allowed for the server agents")
    if (method, route) == ("POST", "/v1/operations"):
        operations = body.get("operations") if isinstance(body, dict) else None
        if (
            not isinstance(operations, list)
            or not operations
            or not all(isinstance(operation, dict) and card_creation(operation) for operation in operations)
        ):
            raise BridgeRefused("the server agents may only create review cards with their source markers")
    if (
        (method, route) == ("POST", "/v1/source-publications")
        and isinstance(body, dict)
        and body.get("proposal_decisions")
    ):
        raise BridgeRefused("the server agents never decide about proposals; the person does in Thoughts")


def card_creation(operation: dict) -> bool:
    """A card thoughts-cli creates with its source markers: never a review, retirement, move or deletion."""
    payload = operation.get("payload")
    return (
        operation.get("entity_type") == "review_card"
        and isinstance(payload, dict)
        and payload.get("source_authority") == "client-v1"
        and isinstance(payload.get("source_change"), dict)
        and payload.get("status") == "approved"
        and "delete_source" not in payload
        and int(operation.get("base_revision") or 0) == 0
    )


class LibraryBridge:
    def __init__(self, app, device_token: str):
        self._app = app
        self._token = device_token
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: httpx.AsyncClient | None = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        app = self._app

        async def marked(scope, receive, send):
            # Only requests made here carry the mark; current_device accepts the agent's token with it only.
            await app({**scope, SCOPE_KEY: True}, receive, send)

        self._loop = loop
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=marked), base_url=BASE_URL, timeout=REQUEST_SECONDS
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body=None,
        content: bytes | None = None,
        params: dict | None = None,
        headers: dict | None = None,
        timeout: float = REQUEST_SECONDS,
    ) -> BridgeResponse:
        check(method, path, json_body)
        if self._client is None or self._loop is None:
            raise BridgeRefused("the server agents are not running")
        outgoing = {"Authorization": f"Bearer {self._token}", "Accept": "application/json", **(headers or {})}
        future = asyncio.run_coroutine_threadsafe(
            self._client.request(
                method, path, json=json_body, content=content, params=params, headers=outgoing
            ),
            self._loop,
        )
        response = future.result(timeout)
        return BridgeResponse(
            response.status_code, {k.lower(): v for k, v in response.headers.items()}, response.content
        )

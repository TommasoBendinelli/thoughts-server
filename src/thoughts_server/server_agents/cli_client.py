# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""thoughts-cli (clients/thoughts-cli) as the server agents' proposal and review-card writer, over the bridge.

thoughts-cli is the headless sync client the Fedora connector uses for create_proposals and
create_review_card: it reads the source, writes the pending-proposal wrappers or the card's markers exactly
as the Mac does, and publishes as its device. Here its one transport method goes through the Library bridge,
so it writes as the Library's agent device, into that Library only, within the bridge's ALLOWED list.

The package is part of the server's wheel (pyproject: force-include); in a source checkout it is found in
clients/thoughts-cli.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .bridge import BASE_URL, BridgeRefused, LibraryBridge


def thoughts_cli():
    try:
        import thoughts_cli
    except ImportError:
        here = Path(__file__).resolve()
        for candidate in (
            here.parents[3] / "clients" / "thoughts-cli",
            Path.cwd() / "clients" / "thoughts-cli",
        ):
            if (candidate / "thoughts_cli" / "__init__.py").is_file():
                sys.path.append(str(candidate))
                break
        import thoughts_cli
    return thoughts_cli


def review_kinds():
    try:
        thoughts_cli()
        import thoughts_cli.review_kinds as kinds
    except ImportError:
        return None
    return kinds


def cli_client(bridge: LibraryBridge, state_dir: Path):
    cli = thoughts_cli()
    from thoughts_cli import api as cli_api

    class BridgeApi(cli_api.ServerApi):
        def __init__(self):
            super().__init__(BASE_URL, "in-process")

        def request(self, method, path, *, payload=None, content=None, headers=None, response_headers=None):
            try:
                response = bridge.request(method, path, json_body=payload, content=content, headers=headers)
            except BridgeRefused as error:
                raise cli_api.ApiError(
                    403, json.dumps({"detail": str(error)}).encode(), method, path
                ) from None
            except TimeoutError as error:
                raise cli_api.TransportError(f"{method} {path}: {error}") from None
            if response_headers is not None:
                response_headers.update(response.headers)
            if response.status >= 400:
                raise cli_api.ApiError(response.status, response.content, method, path)
            return response.status, response.content

    state_dir.mkdir(parents=True, exist_ok=True)
    return cli.ThoughtsClient(
        BASE_URL,
        "in-process",
        state_dir=state_dir / "requests",
        cache_dir=state_dir / "objects",
        api=BridgeApi(),
    )

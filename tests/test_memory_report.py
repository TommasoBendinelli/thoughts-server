# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""GET /v1/server/memory and memory_report: what the server process holds in memory (8 Dec 2026: the API held
1.1 to 1.5 GB without saying what), and handing freed memory back."""
from __future__ import annotations

import sys

from fastapi.testclient import TestClient

from thoughts_server import memory_report
from thoughts_server.api import create_app

AGENT = {"Authorization": "Bearer test-token"}


def test_the_server_says_what_it_holds_in_memory(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/server/memory").status_code == 401
        response = client.get("/v1/server/memory", headers=AGENT)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"process", "allocator", "python", "caches", "trim"}
        assert body["process"]["threads"] >= 1 and body["process"]["uptime_seconds"] >= 0
        assert body["python"]["allocated_blocks"] > 0 and body["python"]["most_numerous"]
        # Each Library's caches, by name, with their entries and the memory they reach.
        library = body["caches"]["libraries"][settings.library_id]
        assert {"listing_answers", "source_dependencies", "content_summaries", "render_checks",
                "reader_plans"} <= set(library)
        assert all(isinstance(cache["bytes"], int) and cache["bytes"] > 0 for cache in library.values())
        # The process-wide caches of the server's modules, functools ones with their entry counts.
        assert any(name.endswith("_READ_CACHE") for name in body["caches"]["process"])
        assert body["caches"]["estimate_complete"] is True
        # Not part of the published API.
        assert "/v1/server/memory" not in client.get("/openapi.json").json()["paths"]


def test_only_the_servers_own_library_is_told(settings):
    app = create_app(settings)
    app.state.server_owner = False  # another Library this process serves (multi_library.LibraryRouter)
    with TestClient(app) as client:
        assert client.get("/v1/server/memory", headers=AGENT).status_code == 404


def test_shared_objects_count_once():
    shared = "x" * 10_000
    first = {"a": shared}
    second = [shared, shared]
    seen: set[int] = set()
    budget = [1000]
    one = memory_report.deep_size(first, seen, budget)
    other = memory_report.deep_size(second, seen, budget)
    assert one > 10_000 > other  # the string is in the first total only
    # The visit budget bounds the work.
    assert memory_report.deep_size(list(range(100)), set(), [3]) < sys.getsizeof(list(range(100))) + 100


def test_trimming_needs_glibc():
    if sys.platform.startswith("linux") and memory_report.allocator() is not None:
        assert isinstance(memory_report.trim(), int)
        assert memory_report.allocator()["in_use_bytes"] > 0
    else:
        assert memory_report.trim() is None and memory_report.allocator() is None
        assert memory_report.start_trimming() is False

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Asking for a login: where GET /v1/ready says to ask (protocol/app-sign-in.md 5)."""
from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from thoughts_server.api import create_app
from thoughts_server.config import Settings, normalize_access_contact


@pytest.mark.parametrize("value, expected", [
    ("owner@example.org", "owner@example.org"),
    ("  first.last+thoughts@mail.example.co.uk \n", "first.last+thoughts@mail.example.co.uk"),
    (None, None),
    ("", None),
    ("   ", None),
    ("Owner <owner@example.org>", None),
    ("owner@example", None),
    ("two words@example.org", None),
    ("owner@example.org?subject=x", None),
    ("owner@example.org,other@example.org", None),
    ("owner@@example.org", None),
    ("ownér@example.org", None),
    ("x" * 250 + "@example.org", None),
])
def test_only_a_plain_address_is_kept(value, expected):
    assert normalize_access_contact(value) == expected


def test_the_environment_sets_it(monkeypatch):
    monkeypatch.setenv("THOUGHTS_ACCESS_CONTACT", " owner@example.org ")
    assert Settings.from_env().access_contact == "owner@example.org"
    monkeypatch.setenv("THOUGHTS_ACCESS_CONTACT", "Owner <owner@example.org>")
    assert Settings.from_env().access_contact is None
    monkeypatch.delenv("THOUGHTS_ACCESS_CONTACT")
    assert Settings.from_env().access_contact is None


def test_ready_names_no_contact_by_default(client):
    answer = client.get("/v1/ready")
    assert answer.status_code == 200
    assert answer.json()["access_contact"] is None


def test_ready_names_the_contact_without_a_token(settings):
    with TestClient(create_app(replace(settings, access_contact="owner@example.org"))) as client:
        answer = client.get("/v1/ready")
        assert answer.status_code == 200
        assert answer.json()["access_contact"] == "owner@example.org"
        # Only the sign-in check needs it: health stays as it was.
        assert client.get("/v1/health").json().get("access_contact") is None

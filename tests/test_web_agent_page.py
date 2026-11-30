# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Thoughts Web's Server agent page (web/js/agent.js): its words for the settings, run with Node."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from thoughts_server import api
from thoughts_server.server_agents import pricing

AGENT_JS = api.WEB_ROOT / "js" / "agent.js"
API_JS = api.WEB_ROOT / "js" / "api.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def run_node(expression: str):
    """Evaluates `expression` with `agent` (agent.js) and `api` (api.js) imported; returns its JSON."""
    script = (
        f"const agent = await import({json.dumps(AGENT_JS.as_uri())});\n"
        f"const api = await import({json.dumps(API_JS.as_uri())});\n"
        f"process.stdout.write(JSON.stringify({expression}));\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_amounts_key_state_and_prices_read_plainly():
    assert run_node('[1.234, 0, 0.001, 10, 2000].map(agent.formatUsd)') == [
        "$1.23", "$0.00", "under $0.01", "$10.00", "$2000.00"]
    assert run_node("""[
        agent.keyLine({configured: true, key_last4: "wxyz", key_status: "ok"}),
        agent.keyLine({configured: true, key_last4: "wxyz", key_status: "rejected"}),
        agent.keyLine({configured: true, key_last4: "wxyz", key_status: null}),
        agent.keyLine({configured: false, key_last4: null}),
    ]""") == [
        "Key …wxyz · works", "Key …wxyz · refused by Anthropic", "Key …wxyz · not checked yet", "No key yet"]
    # The server's own model list, as GET /v1/agent-settings gives it.
    priced = run_node(f"{json.dumps(pricing.model_list())}.map(agent.priceLine)")
    assert priced[0] == "$4 in · $20 out per million tokens"
    assert priced[1] == "$2 in · $10 out per million tokens"
    assert priced[2] == ("$0.10 in · $0.50 out per million tokens "
                         "(prompts up to 100,000 tokens; above: $0.50 in · $2.50 out)")


def test_caps_are_checked_before_they_are_sent():
    session = '{min: 0.05, max: 500}'
    assert run_node(f'["2", " 1.5 ", "$3", "0.05", "500", "0.01", "500.01", "abc", "1.234", "", "-1"]'
                    f'.map((text) => agent.parseCap(text, {session}))') == [
        2, 1.5, 3, 0.05, 500, None, None, None, None, None, None]


def test_the_servers_refusal_is_shown_as_it_says_it():
    rejected = "The Claude API rejected this API key (401 authentication_error); nothing was saved."
    unreachable = "The server could not reach the Claude API to check the key; nothing was saved."
    assert run_node(f"""[
        agent.refusalText(new api.ApiError(422, {json.dumps(rejected)}, {{error_code: "key_rejected"}})),
        agent.refusalText(
            new api.ApiError(503, {json.dumps(unreachable)}, {{error_code: "key_check_unavailable"}})),
        agent.refusalText(new api.ApiError(503, "Service Unavailable", "busy")),
    ]""") == [rejected, unreachable, "The server had a problem (503). Try again shortly."]


def test_session_states_and_the_fallback_model_list_match_the_server():
    assert run_node("""[
        {state: "running", stop_reason: null}, {state: "idle", stop_reason: null},
        {state: "idle", stop_reason: "cap_session"}, {state: "idle", stop_reason: "cap_day"},
        {state: "starting", stop_reason: "no_key"}, {state: "starting", stop_reason: null},
        {state: "idle", stop_reason: "something new"},
    ].map(agent.sessionState)""") == [
        "Running", "Waiting for you", "Stopped at its cap", "Stopped at the day cap", "Waits for a key",
        "Not started", "Waiting for you"]
    # The page's own list (used only when an answer lacks "models") names the server's models and prices.
    text = AGENT_JS.read_text(encoding="utf-8")
    for model in pricing.model_list():
        assert f'"{model["id"]}"' in text and model["label"] in text
    assert run_node("agent.CAPABILITY") == "server_agents_v1"

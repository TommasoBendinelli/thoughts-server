# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Server agent sessions: agent sessions on the Thoughts server with each person's own Anthropic API key,
using only Thoughts tools on that person's Library (protocol/server-agents.md)."""

from .runtime import AGENT_DEVICE_ID, CAPABILITY, CONVERSATION_PREFIX, ServerAgents

__all__ = ["AGENT_DEVICE_ID", "CAPABILITY", "CONVERSATION_PREFIX", "ServerAgents"]

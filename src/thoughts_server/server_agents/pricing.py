# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""What a server agent's API calls cost, from each response's ``usage`` (protocol/server-agents.md,
"Spending").

Prices are US dollars per million tokens, which is the same number as micro-dollars per token, so a
call's cost in micro-USD is the sum of tokens times these prices, rounded up to a whole micro-dollar.
Cache writes are the 5-minute writes the agents make (1.25 times the input price); cache reads are the
model's own read price. Claude Haiku 5.5 is priced by the size of the whole prompt (input plus cache
writes plus cache reads): its first rates up to 100,000 prompt tokens, its second above.

Sources: the Claude API reference of 26 November 2026 (models.md, prompt-caching.md). Claude Haiku 5.5's
cache-read rates are not published there; they are taken as 0.1 times its input rates, the general rule.
The models a server-side fallback can answer with (Claude Opus 5 and Opus 4.8 for Opus 5.5, Claude
Sonnet 5 for Sonnet 5.5) are priced as those models; a model this table does not know is priced at the
highest rates it holds, so the caps never count low.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

DEFAULT_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class Rates:
    """USD per million tokens (= micro-USD per token)."""

    input: Decimal
    output: Decimal
    cache_write: Decimal
    cache_read: Decimal


def _rates(input_price: str, output_price: str, cache_read: str) -> Rates:
    base = Decimal(input_price)
    return Rates(base, Decimal(output_price), base * Decimal("1.25"), Decimal(cache_read))


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    # (prompt tokens up to, rates); None: any size.
    tiers: tuple[tuple[int | None, Rates], ...]
    # The server-side refusal fallback (betas server-side-fallback-2026-07-01, fallbacks "default").
    fallback: bool


MODELS: dict[str, Model] = {
    "claude-opus-5-5": Model(
        "claude-opus-5-5", "Claude Opus 5.5", ((None, _rates("4", "20", "0.20")),), True
    ),
    "claude-sonnet-5-5": Model(
        "claude-sonnet-5-5", "Claude Sonnet 5.5", ((None, _rates("2", "10", "0.20")),), True
    ),
    "claude-haiku-5-5": Model(
        "claude-haiku-5-5",
        "Claude Haiku 5.5",
        ((100_000, _rates("0.10", "0.50", "0.01")), (None, _rates("0.50", "2.50", "0.05"))),
        False,
    ),
}

# Models that may answer for a chosen one (server-side fallback).
OTHER_RATES: dict[str, Rates] = {
    "claude-opus-5": _rates("5", "25", "0.50"),
    "claude-opus-4-8": _rates("5", "25", "0.50"),
    "claude-sonnet-5": _rates("2", "10", "0.20"),
}


def _highest() -> Rates:
    every = [rates for model in MODELS.values() for _limit, rates in model.tiers] + list(OTHER_RATES.values())
    return Rates(
        *(
            max(getattr(rates, field) for rates in every)
            for field in ("input", "output", "cache_write", "cache_read")
        )
    )


HIGHEST = _highest()


def rates_for(model_id: str | None, prompt_tokens: int) -> Rates:
    model = MODELS.get(model_id or "")
    if model is None:
        return OTHER_RATES.get(model_id or "", HIGHEST)
    for limit, rates in model.tiers:
        if limit is None or prompt_tokens <= limit:
            return rates
    return model.tiers[-1][1]


def _field(usage, name: str) -> int:
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


@dataclass(frozen=True)
class Tokens:
    input: int = 0
    output: int = 0
    cache_creation: int = 0
    cache_read: int = 0

    @property
    def prompt(self) -> int:
        return self.input + self.cache_creation + self.cache_read

    @classmethod
    def of(cls, usage) -> Tokens:
        return cls(
            _field(usage, "input_tokens"),
            _field(usage, "output_tokens"),
            _field(usage, "cache_creation_input_tokens"),
            _field(usage, "cache_read_input_tokens"),
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input,
            "output_tokens": self.output,
            "cache_creation_input_tokens": self.cache_creation,
            "cache_read_input_tokens": self.cache_read,
        }


def tokens_cost(model_id: str | None, tokens: Tokens) -> Decimal:
    rates = rates_for(model_id, tokens.prompt)
    return (
        tokens.input * rates.input
        + tokens.output * rates.output
        + tokens.cache_creation * rates.cache_write
        + tokens.cache_read * rates.cache_read
    )


def _iterations(usage) -> list:
    value = usage.get("iterations") if isinstance(usage, dict) else getattr(usage, "iterations", None)
    return list(value) if isinstance(value, list | tuple) else []


def _iteration_model(entry) -> str | None:
    value = entry.get("model") if isinstance(entry, dict) else getattr(entry, "model", None)
    return value if isinstance(value, str) else None


def call_cost(requested_model: str, served_model: str | None, usage) -> tuple[int, Tokens]:
    """The call's cost in micro-USD (rounded up) and its token totals.

    With ``usage.iterations`` (a fallback ran), each iteration is priced as the model that ran it and the
    totals are the iterations' sums; otherwise the top-level usage is priced as the model that answered."""
    entries = [entry for entry in _iterations(usage) if Tokens.of(entry).prompt or Tokens.of(entry).output]
    if entries:
        cost = Decimal(0)
        totals = Tokens()
        for entry in entries:
            tokens = Tokens.of(entry)
            cost += tokens_cost(_iteration_model(entry) or served_model or requested_model, tokens)
            totals = Tokens(
                totals.input + tokens.input,
                totals.output + tokens.output,
                totals.cache_creation + tokens.cache_creation,
                totals.cache_read + tokens.cache_read,
            )
        return math.ceil(cost), totals
    tokens = Tokens.of(usage)
    return math.ceil(tokens_cost(served_model or requested_model, tokens)), tokens


def output_tokens_affordable(model_id: str, prompt_tokens: int, micro_usd: int, cold: bool = False) -> int:
    """How many output tokens ``micro_usd`` pays for after a prompt of ``prompt_tokens``: read from the cache,
    or written to it again when ``cold`` (the cache has likely expired since the last call)."""
    rates = rates_for(model_id, prompt_tokens)
    left = Decimal(micro_usd) - prompt_tokens * (rates.cache_write if cold else rates.cache_read)
    return max(0, int(left / rates.output))


def usd(micro_usd: int) -> float:
    return round(micro_usd / 1_000_000, 6)


def micro(usd_value: float) -> int:
    return int((Decimal(str(usd_value)) * 1_000_000).to_integral_value())


def model_list() -> list[dict]:
    out = []
    for model in MODELS.values():
        tiers = []
        for limit, rates in model.tiers:
            tiers.append(
                {
                    "up_to_prompt_tokens": limit,
                    "input": float(rates.input),
                    "output": float(rates.output),
                    "cache_write": float(rates.cache_write),
                    "cache_read": float(rates.cache_read),
                }
            )
        out.append({"id": model.id, "label": model.label, "usd_per_million_tokens": tiers})
    return out

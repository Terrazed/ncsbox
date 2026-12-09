"""Token pricing for cost *estimates* (USD per million tokens).

Claude Code writes an authoritative `cost-state` record only in some modes (seen with
`claude -p`, not in interactive sessions), so the cost column is usually estimated
from per-message `usage` with this table. Prices: Anthropic first-party API rates as of
2026-11. A Pro/Max/Enterprise subscription is not billed per token: the figure is then
"API-equivalent cost". Override per model via GlobalConfig.pricing_overrides.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write_5m: float | None = None  # default: 1.25 x input
    cache_write_1h: float | None = None  # default: 2 x input

    @property
    def write_5m(self) -> float:
        return self.cache_write_5m if self.cache_write_5m is not None else self.input * 1.25

    @property
    def write_1h(self) -> float:
        return self.cache_write_1h if self.cache_write_1h is not None else self.input * 2.0


PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(8.00, 40.00, 0.20),
    "claude-fable-5-1": Price(10.00, 50.00, 1.00),
    "claude-opus-5-5": Price(4.00, 20.00, 0.20),
    "claude-opus-5": Price(5.00, 25.00, 0.50),
    "claude-sonnet-5-5": Price(2.00, 10.00, 0.10),
    "claude-sonnet-5": Price(2.00, 10.00, 0.20),
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01),
    "claude-haiku-4-5": Price(1.00, 5.00, 0.10),
}


def price_for(model: str, overrides: dict[str, list[float]] | None = None) -> Price | None:
    """Exact id, else longest known prefix (handles dated/suffixed ids)."""
    if overrides and model in overrides:
        return Price(*overrides[model])
    if model in PRICES:
        return PRICES[model]
    best = max((k for k in PRICES if model.startswith(k)), key=len, default=None)
    return PRICES[best] if best else None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    thinking_tokens: int = 0

    @classmethod
    def from_api(cls, u: dict[str, Any] | None) -> Usage:
        u = u or {}
        cc = u.get("cache_creation") or {}
        w5 = int(cc.get("ephemeral_5m_input_tokens") or 0)
        w1 = int(cc.get("ephemeral_1h_input_tokens") or 0)
        total_w = int(u.get("cache_creation_input_tokens") or 0)
        if total_w and not (w5 or w1):
            w5 = total_w  # no breakdown: assume the 5-minute TTL
        details = u.get("output_tokens_details") or {}
        return cls(
            int(u.get("input_tokens") or 0),
            int(u.get("output_tokens") or 0),
            int(u.get("cache_read_input_tokens") or 0),
            w5,
            w1,
            int(details.get("thinking_tokens") or 0),
        )

    def __add__(self, o: Usage) -> Usage:
        return Usage(
            self.input_tokens + o.input_tokens,
            self.output_tokens + o.output_tokens,
            self.cache_read_tokens + o.cache_read_tokens,
            self.cache_write_5m_tokens + o.cache_write_5m_tokens,
            self.cache_write_1h_tokens + o.cache_write_1h_tokens,
            self.thinking_tokens + o.thinking_tokens,
        )

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_5m_tokens + self.cache_write_1h_tokens

    def cost(self, p: Price) -> float:
        return (
            self.input_tokens * p.input
            + self.output_tokens * p.output
            + self.cache_read_tokens * p.cache_read
            + self.cache_write_5m_tokens * p.write_5m
            + self.cache_write_1h_tokens * p.write_1h
        ) / 1e6

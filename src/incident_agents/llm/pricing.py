"""USD per million tokens (Anthropic first-party list prices, Nov 2026). Unknown/local models cost 0."""

from __future__ import annotations

PRICES: dict[str, dict[str, float]] = {
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_read": 0.20},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.20},
    "claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.50},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "cache_read": 0.20},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01},
}
CACHE_WRITE_MULTIPLIER = 1.25


def cost_usd(model: str, usage) -> float:
    price = next((p for name, p in PRICES.items() if model.startswith(name)), None)
    if price is None:
        return 0.0
    return (usage.input_tokens * price["input"]
            + usage.cache_write_tokens * price["input"] * CACHE_WRITE_MULTIPLIER
            + usage.cache_read_tokens * price["cache_read"]
            + usage.output_tokens * price["output"]) / 1_000_000

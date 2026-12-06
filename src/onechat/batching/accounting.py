"""Provider-normalized Decimal cost accounting for Batch API jobs."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .models import NormalizedUsage, Provider

_MILLION = Decimal("1000000")


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1M tokens with explicit batch multiplier (no blind global 0.5)."""

    provider: Provider
    model: str
    input_per_m: Decimal
    output_per_m: Decimal
    cached_input_per_m: Decimal = Decimal("0")
    cache_write_per_m: Decimal = Decimal("0")
    reasoning_per_m: Decimal | None = None
    batch_multiplier: Decimal = Decimal("1")


def compute_item_cost(usage: NormalizedUsage, price: ModelPrice) -> Decimal:
    """Compute exact item USD cost respecting OpenAI/Gemini vs Anthropic cache semantics."""
    if usage.input_includes_cached:
        uncached_input = max(0, usage.input_tokens - usage.cached_input_tokens)
    else:
        uncached_input = max(0, usage.input_tokens)

    reasoning_rate = (
        price.reasoning_per_m if price.reasoning_per_m is not None else price.output_per_m
    )
    input_cost = (
        Decimal(uncached_input) * price.input_per_m
        + Decimal(usage.cached_input_tokens) * price.cached_input_per_m
        + Decimal(usage.cache_write_tokens) * price.cache_write_per_m
    ) / _MILLION
    output_cost = (
        Decimal(usage.output_tokens) * price.output_per_m
        + Decimal(usage.reasoning_tokens) * reasoning_rate
    ) / _MILLION
    total = (input_cost + output_cost) * price.batch_multiplier
    return total.quantize(Decimal("0.000001"))

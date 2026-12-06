"""Phase 1 TDD tests: provider-normalized Decimal cost accounting."""

from __future__ import annotations

from decimal import Decimal

from onechat.batching.accounting import ModelPrice, compute_item_cost
from onechat.batching.models import NormalizedUsage, Provider


def test_openai_cached_tokens_are_subset_of_input() -> None:
    price = ModelPrice(
        provider=Provider.OPENAI,
        model="gpt-5-mini",
        input_per_m=Decimal("1.00"),
        output_per_m=Decimal("4.00"),
        cached_input_per_m=Decimal("0.25"),
        batch_multiplier=Decimal("0.5"),
    )
    usage = NormalizedUsage(
        input_tokens=1_000_000,
        output_tokens=500_000,
        cached_input_tokens=400_000,
    )
    # Uncached input = 600k * $1 = $0.60; cached = 400k * $0.25 = $0.10; output = 500k * $4 = $2.00
    # Total * 0.5 = $2.70 * 0.5 = $1.35
    cost = compute_item_cost(usage, price)
    assert cost == Decimal("1.350000")


def test_anthropic_input_tokens_are_already_uncached() -> None:
    price = ModelPrice(
        provider=Provider.ANTHROPIC,
        model="claude-sonnet",
        input_per_m=Decimal("3.00"),
        output_per_m=Decimal("15.00"),
        cached_input_per_m=Decimal("0.30"),
        cache_write_per_m=Decimal("3.75"),
        batch_multiplier=Decimal("0.5"),
    )
    usage = NormalizedUsage(
        input_tokens=200_000,  # already uncached in Anthropic!
        output_tokens=100_000,
        cached_input_tokens=500_000,
        cache_write_tokens=100_000,
        input_includes_cached=False,
    )
    # 0.2*3 + 0.5*0.3 + 0.1*3.75 + 0.1*15 = 0.6 + 0.15 + 0.375 + 1.5 = 2.625; * 0.5 = 1.3125
    cost = compute_item_cost(usage, price)
    assert cost == Decimal("1.312500")


def test_gemini_includes_thoughts_tokens_in_output_or_reasoning_rate() -> None:
    price = ModelPrice(
        provider=Provider.GEMINI,
        model="gemini-3.8-flash",
        input_per_m=Decimal("0.50"),
        output_per_m=Decimal("2.00"),
        cached_input_per_m=Decimal("0.10"),
        batch_multiplier=Decimal("0.5"),
    )
    usage = NormalizedUsage(
        input_tokens=1_000_000,
        output_tokens=500_000,
        reasoning_tokens=500_000,
    )
    # Input: 1M*0.5 = 0.5; output+reasoning: 1M*2.0 = 2.0; * 0.5 = 1.25
    cost = compute_item_cost(usage, price)
    assert cost == Decimal("1.250000")

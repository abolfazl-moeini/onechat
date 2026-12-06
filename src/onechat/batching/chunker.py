"""Pre-flight chunking against provider limits and upper-bound cost guardrails."""

from __future__ import annotations

import json
import math

from .models import Provider

PROVIDER_LIMITS: dict[Provider, tuple[int, int]] = {
    Provider.OPENAI: (50_000, 200 * 1024 * 1024),
    Provider.ANTHROPIC: (100_000, 256 * 1024 * 1024),
    Provider.GEMINI: (100_000, 2 * 1024 * 1024 * 1024),
}


def chunk_items(
    items: list[dict],
    *,
    provider: Provider | None = None,
    max_items: int | None = None,
    max_bytes: int | None = None,
) -> list[list[dict]]:
    """Split items into provider-safe chunks without breaking individual rows."""
    default_items, default_bytes = PROVIDER_LIMITS.get(
        provider or Provider.OPENAI, (50_000, 200_000_000)
    )
    cap_items = max_items or default_items
    cap_bytes = max_bytes or default_bytes
    if not items:
        return []

    chunks: list[list[dict]] = []
    current: list[dict] = []
    cur_bytes = 0
    for item in items:
        row_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 128
        if current and (len(current) >= cap_items or cur_bytes + row_bytes > cap_bytes):
            chunks.append(current)
            current = []
            cur_bytes = 0
        current.append(item)
        cur_bytes += row_bytes
    if current:
        chunks.append(current)
    return chunks


def estimate_upper_bound_cost_usd(
    items: list[dict],
    *,
    input_per_m: float,
    output_per_m: float,
    batch_multiplier: float = 0.5,
) -> float:
    """Conservative pre-flight upper-bound USD estimate using UTF-8 byte length + max_tokens."""
    total_in_tokens = 0
    total_out_tokens = 0
    for item in items:
        raw_in = json.dumps(item.get("messages", []), ensure_ascii=False) + str(
            item.get("system") or ""
        )
        total_in_tokens += math.ceil(len(raw_in.encode("utf-8")) / 3.0)
        total_out_tokens += int(item.get("max_tokens", 1024))
    raw_cost = (total_in_tokens * input_per_m + total_out_tokens * output_per_m) / 1_000_000.0
    return raw_cost * batch_multiplier

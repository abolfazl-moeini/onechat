"""Validated public entry point for queueing Batch API submissions."""

from __future__ import annotations

import uuid
from collections import Counter
from typing import Any

from ..store import Store
from .chunker import chunk_items, estimate_upper_bound_cost_usd
from .models import Provider
from .store import BatchStore


def _validate_items(items: list[dict[str, Any]]) -> None:
    if not items:
        raise ValueError("Batch input is empty; at least one request is required")
    missing = [
        idx for idx, item in enumerate(items) if not str(item.get("caller_custom_id") or "").strip()
    ]
    if missing:
        raise ValueError(f"Batch item(s) missing caller_custom_id at index {missing}")
    counts = Counter(str(item["caller_custom_id"]) for item in items)
    duplicates = sorted(key for key, count in counts.items() if count > 1)
    if duplicates:
        raise ValueError(f"Duplicate caller_custom_id(s): {duplicates}")


def _check_budget(
    items: list[dict[str, Any]],
    max_cost_usd: float | None,
    input_per_m: float | None,
    output_per_m: float | None,
) -> None:
    if max_cost_usd is None or input_per_m is None or output_per_m is None:
        return
    estimate = estimate_upper_bound_cost_usd(
        items, input_per_m=input_per_m, output_per_m=output_per_m
    )
    if estimate > max_cost_usd:
        raise ValueError(
            f"Estimated batch cost ${estimate:.6f} exceeds max_cost_usd=${max_cost_usd:.6f}"
        )


def submit_batch(
    store: Store,
    default_retry_budget: int,
    provider: str | Any,
    model: str,
    items: list[dict[str, Any]],
    *,
    endpoint: str = "/v1/chat/completions",
    retry_budget: int | None = None,
    max_cost_usd: float | None = None,
    input_per_m: float | None = None,
    output_per_m: float | None = None,
    run_id: str | None = None,
) -> list[str]:
    """Queue durable Batch API chunk(s) in SQLite and return their batch_id(s)."""
    _validate_items(items)
    prov = provider if isinstance(provider, Provider) else Provider(str(provider))
    _check_budget(items, max_cost_usd, input_per_m, output_per_m)
    budget = default_retry_budget if retry_budget is None else retry_budget
    batch_store = BatchStore(store)
    chunks = chunk_items(items, provider=prov)
    group_id = f"grp_{uuid.uuid4().hex[:12]}" if len(chunks) > 1 else None
    return [
        batch_store.create_draft(
            prov,
            model,
            chunk,
            endpoint=endpoint,
            retry_budget=budget,
            group_id=group_id,
            max_cost_usd=max_cost_usd,
            run_id=run_id,
        )
        for chunk in chunks
    ]

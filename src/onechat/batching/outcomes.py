"""Terminal-outcome synthesis, cost scoring, and missing-item repair for batch downloads.

Extracted from ``poller.py`` so the daemon keeps its orchestration surface within Rule 6.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .accounting import ModelPrice, compute_item_cost
from .models import JobState, ParsedItemResult, RemoteSnapshot

if TYPE_CHECKING:
    from .store import BatchStore

EXPIRED_STATES = {"expired", "JOB_STATE_EXPIRED", "cancelled", "JOB_STATE_CANCELLED"}
TERMINAL_STATES = frozenset(
    {JobState.COMPLETED, JobState.PARTIAL_FAILED, JobState.EXPIRED, JobState.FAILED}
)


def synthesize_missing(
    store: BatchStore, batch_id: str, status: RemoteSnapshot, parsed: list[ParsedItemResult]
) -> None:
    """Never lose an item that a terminal batch omitted from its output file."""
    seen_keys = {r.item_key for r in parsed}
    missing_status = "expired" if status.remote_state in EXPIRED_STATES else "failed_retryable"
    for item in store.load_items(batch_id):
        if item.item_key not in seen_keys:
            parsed.append(
                ParsedItemResult(
                    item_key=item.item_key,
                    status=missing_status,
                    error_code=missing_status,
                    error_message="item omitted from terminal batch output",
                )
            )


def score_results(
    parsed: list[ParsedItemResult], model: str, pricing: dict[str, ModelPrice]
) -> list[tuple[ParsedItemResult, float]]:
    price = pricing.get(model)
    scored: list[tuple[ParsedItemResult, float]] = []
    for result in parsed:
        cost = (
            float(compute_item_cost(result.usage, price))
            if (price is not None and result.status == "succeeded")
            else 0.0
        )
        scored.append((result, cost))
    return scored


def terminal_state(succ: int, exp: int, fail: int, status: RemoteSnapshot) -> JobState:
    if fail == 0 and exp == 0 and succ > 0:
        return JobState.COMPLETED
    if succ > 0:
        return JobState.PARTIAL_FAILED
    if exp > 0 or status.remote_state in EXPIRED_STATES:
        return JobState.EXPIRED
    return JobState.FAILED

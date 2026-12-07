"""Draft creation and bounded retry-batch spawning for onechat.batching.

Extracted from ``store.py`` so the store keeps its job-lifecycle surface within Rule 6
(<= 300 lines/file, <= 40 lines/function).
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from .models import (
    VALID_TRANSITIONS,
    BatchItem,
    BatchLeaseLost,
    ItemState,
    JobState,
    Provider,
    utcnow_iso,
)

if TYPE_CHECKING:
    from .store import BatchStore


def _draft_item_rows(store: BatchStore, batch_id: str, items: list[dict]) -> list[tuple]:
    rows: list[tuple] = []
    for raw in items:
        key = store.make_item_key(batch_id, raw["caller_custom_id"])
        rows.append(
            (
                batch_id,
                key,
                raw["caller_custom_id"],
                BatchItem(item_key=key, **raw).model_dump_json(),
                ItemState.PENDING.value,
            )
        )
    return rows


def _insert_job_row(
    store: BatchStore,
    batch_id: str,
    provider: Provider,
    model: str,
    *,
    endpoint: str,
    retry_budget: int,
    parent_batch_id: str | None,
    attempt: int,
    group_id: str | None,
    max_cost_usd: float | None,
    run_id: str | None,
    now: str,
) -> None:
    store._conn.execute(
        "INSERT INTO batch_jobs(batch_id, intent_id, group_id, parent_batch_id, attempt, "
        "retry_budget, provider, model, endpoint, state, max_cost_usd, run_id, created_at, "
        "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            batch_id,
            f"int_{uuid.uuid4().hex}",
            group_id,
            parent_batch_id,
            attempt,
            max(0, retry_budget),
            provider.value,
            model,
            endpoint,
            JobState.DRAFT.value,
            max_cost_usd,
            store._redact(run_id) if run_id else None,
            now,
            now,
        ),
    )


def _insert_draft_rows(
    store: BatchStore,
    batch_id: str,
    provider: Provider,
    model: str,
    items: list[dict],
    *,
    endpoint: str,
    retry_budget: int,
    parent_batch_id: str | None,
    attempt: int,
    group_id: str | None,
    max_cost_usd: float | None,
    run_id: str | None,
) -> None:
    now = utcnow_iso()
    _insert_job_row(
        store,
        batch_id,
        provider,
        model,
        endpoint=endpoint,
        retry_budget=retry_budget,
        parent_batch_id=parent_batch_id,
        attempt=attempt,
        group_id=group_id,
        max_cost_usd=max_cost_usd,
        run_id=run_id,
        now=now,
    )
    store._conn.executemany(
        "INSERT INTO batch_items(batch_id, item_key, caller_custom_id, "
        "request_json, state) VALUES(?,?,?,?,?)",
        _draft_item_rows(store, batch_id, items),
    )


def create_draft(
    store: BatchStore,
    provider: Provider,
    model: str,
    items: list[dict],
    *,
    endpoint: str = "/v1/chat/completions",
    retry_budget: int = 2,
    parent_batch_id: str | None = None,
    attempt: int = 1,
    group_id: str | None = None,
    max_cost_usd: float | None = None,
    run_id: str | None = None,
) -> str:
    batch_id = f"b_{uuid.uuid4().hex[:16]}"
    with store._lock, store._conn:
        _insert_draft_rows(
            store,
            batch_id,
            provider,
            model,
            items,
            endpoint=endpoint,
            retry_budget=retry_budget,
            parent_batch_id=parent_batch_id,
            attempt=attempt,
            group_id=group_id,
            max_cost_usd=max_cost_usd,
            run_id=run_id,
        )
    return batch_id


def _retry_items(store: BatchStore, parent_batch_id: str) -> list[dict[str, Any]]:
    failed = store._conn.execute(
        "SELECT request_json FROM batch_items WHERE batch_id=? "
        "AND state IN ('failed_retryable','expired') ORDER BY rowid",
        (parent_batch_id,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in failed:
        req = json.loads(row["request_json"])
        req.pop("item_key", None)
        items.append(req)
    return items


def _spawn_in_tx(store: BatchStore, parent_batch_id: str, owner: str) -> str | None:
    parent = store._conn.execute(
        "SELECT * FROM batch_jobs WHERE batch_id=?", (parent_batch_id,)
    ).fetchone()
    if parent is None or int(parent["retry_budget"]) <= 0:
        return None
    if parent["lease_owner"] != owner:
        raise BatchLeaseLost(f"batch {parent_batch_id} lease lost for {owner!r}")
    cur_state = JobState(parent["state"])
    if JobState.RESUMED not in VALID_TRANSITIONS[cur_state]:
        return None
    max_cost = parent["max_cost_usd"]
    if max_cost is not None and _lineage_cost_in_tx(store, parent_batch_id) >= float(max_cost):
        return None
    retry_items = _retry_items(store, parent_batch_id)
    if not retry_items:
        return None
    child_id = f"b_{uuid.uuid4().hex[:16]}"
    _insert_draft_rows(
        store,
        child_id,
        Provider(parent["provider"]),
        parent["model"],
        retry_items,
        endpoint=parent["endpoint"],
        retry_budget=int(parent["retry_budget"]) - 1,
        parent_batch_id=parent_batch_id,
        attempt=int(parent["attempt"]) + 1,
        group_id=parent["group_id"],
        max_cost_usd=max_cost,
        run_id=parent["run_id"],
    )
    store._conn.execute(
        "UPDATE batch_jobs SET state=?, updated_at=? WHERE batch_id=? AND lease_owner=?",
        (JobState.RESUMED.value, utcnow_iso(), parent_batch_id, owner),
    )
    return child_id


def spawn_retry_batch(store: BatchStore, parent_batch_id: str, owner: str) -> str | None:
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        try:
            child_id = _spawn_in_tx(store, parent_batch_id, owner)
            if child_id is None:
                store._conn.rollback()
            else:
                store._conn.commit()
            return child_id
        except Exception:
            store._conn.rollback()
            raise


def _lineage_cost_in_tx(store: BatchStore, batch_id: str) -> float:
    total = 0.0
    cur_id: str | None = batch_id
    while cur_id:
        row = store._conn.execute(
            "SELECT total_cost_usd, parent_batch_id FROM batch_jobs WHERE batch_id=?",
            (cur_id,),
        ).fetchone()
        if not row:
            break
        total += float(row["total_cost_usd"] or 0.0)
        cur_id = row["parent_batch_id"]
    return total

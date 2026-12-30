"""Parsed-result persistence and the single-shot spend rollup for onechat.batching."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .models import BatchLeaseLost, NormalizedUsage, ParsedItemResult, utcnow_iso

if TYPE_CHECKING:
    from .store import BatchStore


def _leased_job(store: BatchStore, batch_id: str, owner: str) -> Any:
    job = store._conn.execute("SELECT * FROM batch_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    if job is None:
        raise KeyError(f"Unknown batch_id: {batch_id}")
    if job["lease_owner"] != owner:
        raise BatchLeaseLost(f"batch {batch_id} lease lost for {owner!r}")
    return job


def _usage_totals(usage: NormalizedUsage) -> tuple[int, int]:
    total_in = (
        usage.input_tokens
        if usage.input_includes_cached
        else usage.input_tokens + usage.cached_input_tokens + usage.cache_write_tokens
    )
    return total_in, usage.output_tokens + usage.reasoning_tokens


def _update_item(store: BatchStore, batch_id: str, res: ParsedItemResult, cost: float) -> None:
    usage = res.usage
    store._conn.execute(
        "UPDATE batch_items SET state=?, output_text=?, finish_reason=?, "
        "error_code=?, error_message=?, input_tokens=?, output_tokens=?, "
        "cached_input_tokens=?, cache_write_tokens=?, reasoning_tokens=?, "
        "cost_usd=?, raw_response_json=? WHERE batch_id=? AND item_key=?",
        (
            res.status,
            res.output_text,
            res.finish_reason,
            res.error_code,
            store._redact(res.error_message) if res.error_message else None,
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_input_tokens,
            usage.cache_write_tokens,
            usage.reasoning_tokens,
            cost,
            store._redact(res.raw_json) if res.raw_json else "{}",
            batch_id,
            res.item_key,
        ),
    )


def _insert_usage(
    store: BatchStore,
    job: Any,
    batch_id: str,
    ts: float,
    total_in: int,
    total_out: int,
    total_cost: float,
) -> None:
    store._conn.execute(
        "INSERT INTO usage(ts, executor_id, session_id, run_id, input_tokens, "
        "output_tokens, cost_usd, stop) VALUES(?,?,?,?,?,?,?,?)",
        (
            ts,
            f"batch:{job['provider']}:{job['model']}",
            batch_id,
            store._redact(job["run_id"]) if job["run_id"] else None,
            total_in,
            total_out,
            total_cost,
            "done",
        ),
    )


def record_parsed_results(
    store: BatchStore,
    batch_id: str,
    owner: str,
    parsed_rows: list[tuple[ParsedItemResult, float]],
    *,
    now_ts: float | None = None,
) -> float:
    ts = time.time() if now_ts is None else now_ts
    total_cost = 0.0
    total_in = total_out = 0
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        try:
            job = _leased_job(store, batch_id, owner)
            if int(job["usage_recorded"]) == 0:
                for res, cost in parsed_rows:
                    total_cost += cost
                    rows_in, rows_out = _usage_totals(res.usage)
                    total_in += rows_in
                    total_out += rows_out
                    _update_item(store, batch_id, res, cost)
                cas = store._conn.execute(
                    "UPDATE batch_jobs SET total_cost_usd=?, usage_recorded=1, updated_at=? "
                    "WHERE batch_id=? AND lease_owner=? AND usage_recorded=0",
                    (total_cost, utcnow_iso(), batch_id, owner),
                )
                if cas.rowcount == 1:
                    _insert_usage(store, job, batch_id, ts, total_in, total_out, total_cost)
            else:
                total_cost = float(job["total_cost_usd"] or 0.0)
            store._conn.commit()
        except Exception:
            store._conn.rollback()
            raise
    return total_cost


def lineage_cost_usd(store: BatchStore, batch_id: str) -> float:
    total = 0.0
    cur_id: str | None = batch_id
    while cur_id:
        row = store.get_job(cur_id)
        if not row:
            break
        total += float(row["total_cost_usd"] or 0.0)
        cur_id = row["parent_batch_id"]
    return total

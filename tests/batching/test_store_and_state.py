"""Phase 1 TDD tests: BatchStore shared SQLite WAL, CAS lease fencing, state machine, chunker."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from onechat.batching.chunker import chunk_items, estimate_upper_bound_cost_usd
from onechat.batching.models import (
    VALID_TRANSITIONS,
    BatchLeaseLost,
    JobState,
    NormalizedUsage,
    ParsedItemResult,
    Provider,
)
from onechat.batching.store import BatchStore
from onechat.store import Store


def _sample_items(count: int = 2) -> list[dict]:
    return [
        {
            "caller_custom_id": f"task-{i}",
            "messages": [{"role": "user", "content": f"hello {i}"}],
            "max_tokens": 256,
        }
        for i in range(count)
    ]


def test_shared_store_memory_and_disk_permissions(tmp_path: Path) -> None:
    mem_store = Store(":memory:")
    b_mem = BatchStore(mem_store)
    bid = b_mem.create_draft(Provider.OPENAI, "gpt-5-mini", _sample_items(1))
    job = b_mem.get_job(bid)
    assert job is not None
    assert job["state"] == JobState.DRAFT.value
    mem_store.close()

    db_file = tmp_path / "sec" / "onechat.db"
    disk_store = Store(db_file)
    BatchStore(disk_store)
    assert stat.S_IMODE(db_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
    disk_store.close()


def test_state_transitions_and_illegal_rejected() -> None:
    store = Store(":memory:", secret_values=["sk-secret-xyz"])
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _sample_items(1))

    owner = "worker-1"
    assert bs.claim_job(bid, owner, lease_until=1000.0, now_ts=10.0) is True
    bs.transition(bid, owner, JobState.UPLOADING)
    bs.transition(bid, owner, JobState.UPLOADED, remote_file_id="file-1")
    bs.transition(bid, owner, JobState.SUBMITTING)

    # Illegal: cannot jump straight from SUBMITTING to PARSED
    with pytest.raises(ValueError, match="Illegal transition"):
        bs.transition(bid, owner, JobState.PARSED)

    # Transient error updates attempts & redacts secrets without illegal self-transition
    bs.record_transient_error(bid, owner, "HTTP 503 with key sk-secret-xyz", next_poll_at=50.0)
    row = bs.get_job(bid)
    assert row is not None
    assert "sk-secret-xyz" not in (row["last_error"] or "")
    assert row["poll_attempts"] == 1
    assert row["state"] == JobState.SUBMITTING.value
    assert JobState.DRAFT in VALID_TRANSITIONS
    store.close()


def test_cas_lease_fencing_and_reclaim() -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.ANTHROPIC, "claude-sonnet", _sample_items(1))

    assert bs.claim_job(bid, "worker-a", lease_until=100.0, now_ts=10.0) is True
    assert bs.claim_job(bid, "worker-b", lease_until=200.0, now_ts=50.0) is False

    # After lease expires at t=101, worker-b can reclaim
    assert bs.claim_job(bid, "worker-b", lease_until=200.0, now_ts=101.0) is True
    # Stale worker-a fails closed with BatchLeaseLost
    with pytest.raises(BatchLeaseLost):
        bs.transition(bid, "worker-a", JobState.SUBMITTING)
    store.close()


def test_idempotent_usage_rollup_and_retry_budget_lock() -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.OPENAI,
        "gpt-5-mini",
        _sample_items(2),
        retry_budget=1,
        run_id="run-42",
    )
    items = bs.load_items(bid)
    owner = "w1"
    bs.claim_job(bid, owner, lease_until=500.0, now_ts=1.0)
    bs.transition(bid, owner, JobState.UPLOADING)
    bs.transition(bid, owner, JobState.UPLOADED)
    bs.transition(bid, owner, JobState.SUBMITTING)
    bs.transition(bid, owner, JobState.SUBMITTED, remote_batch_id="batch_1")
    bs.transition(bid, owner, JobState.POLLING)
    bs.transition(bid, owner, JobState.DOWNLOADING)
    bs.transition(bid, owner, JobState.PARTIAL_FAILED)

    res = [
        (
            ParsedItemResult(
                item_key=items[0].item_key,
                status="succeeded",
                output_text="ok",
                finish_reason="stop",
                usage=NormalizedUsage(input_tokens=100, output_tokens=50),
                raw_json="{}",
            ),
            0.01,
        ),
        (
            ParsedItemResult(
                item_key=items[1].item_key,
                status="failed_retryable",
                error_code="503",
                error_message="unavailable",
                raw_json="{}",
            ),
            0.0,
        ),
    ]
    bs.record_parsed_results(bid, owner, res, now_ts=20.0)
    bs.transition(bid, owner, JobState.PARSED)

    # Calling record_parsed_results twice must NOT double-credit Store.usage
    bs.record_parsed_results(bid, owner, res, now_ts=21.0)
    assert store.spend(since_ts=0.0, run_id="run-42") == pytest.approx(0.01)

    # Spawn child retry batch -> only 1 failed item, retry_budget becomes 0
    child_id = bs.spawn_retry_batch(bid, owner)
    assert child_id is not None
    child_items = bs.load_items(child_id)
    assert len(child_items) == 1
    assert child_items[0].caller_custom_id == "task-1"
    assert bs.get_job(child_id)["retry_budget"] == 0

    # Curator #763: once retry_budget == 0, spawn_retry_batch returns None permanently
    assert bs.spawn_retry_batch(child_id, owner) is None
    store.close()


def test_chunker_splits_by_count_and_checks_budget() -> None:
    items = _sample_items(5)
    chunks = chunk_items(items, max_items=2, max_bytes=10_000_000)
    assert [len(c) for c in chunks] == [2, 2, 1]

    est = estimate_upper_bound_cost_usd(items, input_per_m=1.0, output_per_m=4.0)
    assert est > 0.0

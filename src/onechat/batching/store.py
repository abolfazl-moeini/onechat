"""Crash-safe SQLite WAL batch store sharing onechat Store's connection, lock, and redactor.

Job lifecycle (claims, leases, transitions, item loading) lives here; draft/retry queueing
lives in :mod:`onechat.batching.queue` and result accounting in
:mod:`onechat.batching.results` so every file stays within the Rule 6 budget.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ..store import Store
from . import queue, results
from .models import (
    VALID_TRANSITIONS,
    BatchItem,
    BatchLeaseLost,
    JobState,
    ParsedItemResult,
    Provider,
    utcnow_iso,
)
from .schema import BATCH_SCHEMA, BATCH_SCHEMA_VERSION, MUTABLE_JOB_COLUMNS


class BatchStore:
    """Shares onechat Store's connection, lock, WAL/secure_delete PRAGMAs, and redactor."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._conn = store._conn
        self._lock = store._lock
        self._redact = store._redact
        with self._lock, self._conn:
            self._conn.executescript(BATCH_SCHEMA)
            self._conn.execute(
                "INSERT INTO schema_versions(component, version) VALUES('batching', ?) "
                "ON CONFLICT(component) DO UPDATE SET version=excluded.version "
                "WHERE excluded.version > schema_versions.version",
                (BATCH_SCHEMA_VERSION,),
            )

    @staticmethod
    def make_item_key(batch_id: str, caller_custom_id: str) -> str:
        raw = f"{batch_id}:{caller_custom_id}".encode()
        return f"it_{hashlib.blake2b(raw, digest_size=12).hexdigest()}"

    def create_draft(
        self,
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
        return queue.create_draft(
            self,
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

    def get_job(self, batch_id: str) -> dict[str, Any] | None:
        return self._store._query_row("SELECT * FROM batch_jobs WHERE batch_id=?", (batch_id,))

    def list_jobs(self, state: str | None = None) -> list[dict[str, Any]]:
        if state:
            return self._store._query(
                "SELECT * FROM batch_jobs WHERE state=? ORDER BY created_at DESC", (state,)
            )
        return self._store._query("SELECT * FROM batch_jobs ORDER BY created_at DESC")

    def claim_job(self, batch_id: str, owner: str, lease_until: float, now_ts: float) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE batch_jobs SET lease_owner=?, lease_until=? WHERE batch_id=? "
                    "AND (lease_owner IS NULL OR lease_until <= ? OR lease_owner = ?)",
                    (owner, lease_until, batch_id, now_ts, owner),
                )
                self._conn.commit()
                return cur.rowcount == 1
            except Exception:
                self._conn.rollback()
                raise

    def renew_lease(self, batch_id: str, owner: str, lease_until: float) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE batch_jobs SET lease_until=? WHERE batch_id=? AND lease_owner=?",
                (lease_until, batch_id, owner),
            )
            return cur.rowcount == 1

    def release_lease(self, batch_id: str, owner: str) -> None:
        self._store._exec(
            "UPDATE batch_jobs SET lease_owner=NULL, lease_until=0 "
            "WHERE batch_id=? AND lease_owner=?",
            (batch_id, owner),
        )

    def transition(self, batch_id: str, owner: str, to_state: JobState, **fields: Any) -> None:
        bad_cols = set(fields) - MUTABLE_JOB_COLUMNS
        if bad_cols:
            raise ValueError(f"Unsupported batch_jobs column(s): {sorted(bad_cols)}")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT state, lease_owner FROM batch_jobs WHERE batch_id=?", (batch_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown batch_id: {batch_id}")
                if row["lease_owner"] != owner:
                    raise BatchLeaseLost(
                        f"batch {batch_id} owned by {row['lease_owner']!r}, not {owner!r}"
                    )
                cur_state = JobState(row["state"])
                if to_state not in VALID_TRANSITIONS[cur_state]:
                    raise ValueError(f"Illegal transition {cur_state} -> {to_state} for {batch_id}")
                if "last_error" in fields and fields["last_error"] is not None:
                    fields["last_error"] = self._redact(str(fields["last_error"]))
                updates = {"state": to_state.value, "updated_at": utcnow_iso(), **fields}
                cols = ", ".join(f"{k}=?" for k in updates)
                self._conn.execute(
                    f"UPDATE batch_jobs SET {cols} WHERE batch_id=? AND lease_owner=?",
                    (*updates.values(), batch_id, owner),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def record_transient_error(
        self, batch_id: str, owner: str, error: str, *, next_poll_at: float
    ) -> None:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE batch_jobs SET poll_attempts=poll_attempts+1, next_poll_at=?, "
                "last_error=?, updated_at=? WHERE batch_id=? AND lease_owner=?",
                (next_poll_at, self._redact(error), utcnow_iso(), batch_id, owner),
            )
            if cur.rowcount != 1:
                raise BatchLeaseLost(f"batch {batch_id} lease lost for {owner!r}")

    def fetch_actionable(self, now_ts: float) -> list[dict[str, Any]]:
        return self._store._query(
            "SELECT * FROM batch_jobs WHERE state IN ("
            "'draft','uploading','uploaded','submitting',"
            "'submission_unknown','submitted','polling','downloading',"
            "'completed','partial_failed','expired'"
            ") AND next_poll_at <= ? AND (lease_owner IS NULL OR lease_until <= ?) "
            "ORDER BY provider, next_poll_at ASC",
            (now_ts, now_ts),
        )

    def load_items(self, batch_id: str) -> list[BatchItem]:
        rows = self._store._query(
            "SELECT request_json FROM batch_items WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )
        return [BatchItem.model_validate_json(r["request_json"]) for r in rows]

    def load_results(self, batch_id: str) -> list[dict[str, Any]]:
        return self._store._query(
            "SELECT * FROM batch_items WHERE batch_id=? ORDER BY rowid", (batch_id,)
        )

    def record_parsed_results(
        self,
        batch_id: str,
        owner: str,
        results_rows: list[tuple[ParsedItemResult, float]],
        *,
        now_ts: float | None = None,
    ) -> float:
        return results.record_parsed_results(self, batch_id, owner, results_rows, now_ts=now_ts)

    def lineage_cost_usd(self, batch_id: str) -> float:
        return results.lineage_cost_usd(self, batch_id)

    def spawn_retry_batch(self, parent_batch_id: str, owner: str) -> str | None:
        return queue.spawn_retry_batch(self, parent_batch_id, owner)

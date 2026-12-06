"""Crash-safe SQLite WAL batch store sharing onechat Store's connection, lock, and redactor."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any

from ..store import Store
from .models import (
    VALID_TRANSITIONS,
    BatchItem,
    BatchLeaseLost,
    ItemState,
    JobState,
    ParsedItemResult,
    Provider,
    utcnow_iso,
)

BATCH_SCHEMA_VERSION = 1

_BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_jobs (
    batch_id         TEXT PRIMARY KEY,
    intent_id        TEXT UNIQUE NOT NULL,
    group_id         TEXT,
    parent_batch_id  TEXT REFERENCES batch_jobs(batch_id),
    attempt          INTEGER NOT NULL DEFAULT 1,
    retry_budget     INTEGER NOT NULL DEFAULT 2,
    provider         TEXT NOT NULL,
    model            TEXT NOT NULL,
    endpoint         TEXT NOT NULL DEFAULT '/v1/chat/completions',
    state            TEXT NOT NULL,
    remote_file_id   TEXT,
    remote_batch_id  TEXT,
    input_jsonl_path TEXT,
    output_path      TEXT,
    error_path       TEXT,
    poll_attempts    INTEGER NOT NULL DEFAULT 0,
    next_poll_at     REAL NOT NULL DEFAULT 0,
    lease_owner      TEXT,
    lease_until      REAL NOT NULL DEFAULT 0,
    max_cost_usd     REAL,
    total_cost_usd   REAL NOT NULL DEFAULT 0.0,
    usage_recorded   INTEGER NOT NULL DEFAULT 0,
    run_id           TEXT,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_remote_unique
    ON batch_jobs(provider, remote_batch_id) WHERE remote_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_batch_poll
    ON batch_jobs(state, next_poll_at, lease_until);
CREATE TABLE IF NOT EXISTS batch_items (
    batch_id            TEXT NOT NULL REFERENCES batch_jobs(batch_id) ON DELETE CASCADE,
    item_key            TEXT NOT NULL,
    caller_custom_id    TEXT NOT NULL,
    request_json        TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'pending',
    output_text         TEXT,
    finish_reason       TEXT,
    error_code          TEXT,
    error_message       TEXT,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_usd            REAL NOT NULL DEFAULT 0.0,
    raw_response_json   TEXT,
    PRIMARY KEY (batch_id, item_key),
    UNIQUE (batch_id, caller_custom_id)
);
CREATE TABLE IF NOT EXISTS batch_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   TEXT NOT NULL REFERENCES batch_jobs(batch_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    detail     TEXT,
    created_at TEXT NOT NULL
);
"""


class BatchStore:
    """Shares onechat Store's connection, lock, WAL/secure_delete PRAGMAs, and redactor."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._conn = store._conn
        self._lock = store._lock
        self._redact = store._redact
        with self._lock, self._conn:
            self._conn.executescript(_BATCH_SCHEMA)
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
        batch_id = f"b_{uuid.uuid4().hex[:16]}"
        intent_id = f"int_{uuid.uuid4().hex}"
        now = utcnow_iso()
        redacted_run = self._redact(run_id) if run_id else None
        rows = []
        for raw in items:
            caller_id = raw["caller_custom_id"]
            item_key = self.make_item_key(batch_id, caller_id)
            req = BatchItem(item_key=item_key, **raw)
            rows.append(
                (batch_id, item_key, caller_id, req.model_dump_json(), ItemState.PENDING.value)
            )
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO batch_jobs(batch_id, intent_id, group_id, parent_batch_id, attempt, "
                "retry_budget, provider, model, endpoint, state, max_cost_usd, run_id, created_at, "
                "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    intent_id,
                    group_id,
                    parent_batch_id,
                    attempt,
                    max(0, retry_budget),
                    provider.value,
                    model,
                    endpoint,
                    JobState.DRAFT.value,
                    max_cost_usd,
                    redacted_run,
                    now,
                    now,
                ),
            )
            self._conn.executemany(
                "INSERT INTO batch_items(batch_id, item_key, caller_custom_id, "
                "request_json, state) VALUES(?,?,?,?,?)",
                rows,
            )
        return batch_id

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
            "'submission_unknown','submitted','polling','downloading'"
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
        results: list[tuple[ParsedItemResult, float]],
        *,
        now_ts: float | None = None,
    ) -> float:
        ts = time.time() if now_ts is None else now_ts
        total_cost = 0.0
        total_in = total_out = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                job = self._conn.execute(
                    "SELECT * FROM batch_jobs WHERE batch_id=?", (batch_id,)
                ).fetchone()
                if job is None:
                    raise KeyError(f"Unknown batch_id: {batch_id}")
                if job["lease_owner"] != owner:
                    raise BatchLeaseLost(f"batch {batch_id} lease lost for {owner!r}")
                for res, cost in results:
                    total_cost += cost
                    total_in += res.usage.input_tokens + res.usage.cached_input_tokens
                    total_out += res.usage.output_tokens + res.usage.reasoning_tokens
                    self._conn.execute(
                        "UPDATE batch_items SET state=?, output_text=?, finish_reason=?, "
                        "error_code=?, error_message=?, input_tokens=?, output_tokens=?, "
                        "cached_input_tokens=?, cache_write_tokens=?, reasoning_tokens=?, "
                        "cost_usd=?, raw_response_json=? WHERE batch_id=? AND item_key=?",
                        (
                            res.status,
                            res.output_text,
                            res.finish_reason,
                            res.error_code,
                            self._redact(res.error_message) if res.error_message else None,
                            res.usage.input_tokens,
                            res.usage.output_tokens,
                            res.usage.cached_input_tokens,
                            res.usage.cache_write_tokens,
                            res.usage.reasoning_tokens,
                            cost,
                            res.raw_json,
                            batch_id,
                            res.item_key,
                        ),
                    )
                cas = self._conn.execute(
                    "UPDATE batch_jobs SET total_cost_usd=?, usage_recorded=1, updated_at=? "
                    "WHERE batch_id=? AND lease_owner=? AND usage_recorded=0",
                    (total_cost, utcnow_iso(), batch_id, owner),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if cas.rowcount == 1:
            self._store.record_usage(
                ts=ts,
                executor_id=f"batch:{job['provider']}:{job['model']}",
                session_id=batch_id,
                run_id=job["run_id"],
                input_tokens=total_in,
                output_tokens=total_out,
                cost_usd=total_cost,
                stop="done",
            )
        return total_cost

    def lineage_cost_usd(self, batch_id: str) -> float:
        total = 0.0
        cur_id: str | None = batch_id
        while cur_id:
            row = self.get_job(cur_id)
            if not row:
                break
            total += float(row["total_cost_usd"] or 0.0)
            cur_id = row["parent_batch_id"]
        return total

    def spawn_retry_batch(self, parent_batch_id: str, owner: str) -> str | None:
        parent = self.get_job(parent_batch_id)
        if not parent or parent["lease_owner"] != owner or int(parent["retry_budget"]) <= 0:
            return None
        max_cost = parent["max_cost_usd"]
        if max_cost is not None and self.lineage_cost_usd(parent_batch_id) >= float(max_cost):
            return None
        failed = self._store._query(
            "SELECT request_json FROM batch_items WHERE batch_id=? "
            "AND state IN ('failed_retryable','expired') ORDER BY rowid",
            (parent_batch_id,),
        )
        if not failed:
            return None
        retry_items = []
        for row in failed:
            req = json.loads(row["request_json"])
            req.pop("item_key", None)
            retry_items.append(req)
        child_id = self.create_draft(
            provider=Provider(parent["provider"]),
            model=parent["model"],
            items=retry_items,
            endpoint=parent["endpoint"],
            retry_budget=int(parent["retry_budget"]) - 1,
            parent_batch_id=parent_batch_id,
            attempt=int(parent["attempt"]) + 1,
            group_id=parent["group_id"],
            max_cost_usd=max_cost,
            run_id=parent["run_id"],
        )
        self.transition(parent_batch_id, owner, JobState.RESUMED)
        return child_id

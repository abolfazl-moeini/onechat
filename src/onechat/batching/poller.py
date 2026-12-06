"""Async crash-safe BatchDaemon poller, reconciler, and artifact GC."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .accounting import ModelPrice, compute_item_cost
from .adapters.base import BatchAdapter
from .models import JobState, Provider, RemoteSnapshot
from .store import BatchStore

log = logging.getLogger("onechat.batch_daemon")


class BatchDaemon:
    """Provider-isolated async Batch API poller with CAS leases and crash recovery."""

    def __init__(
        self,
        store: BatchStore,
        adapters: dict[Provider, BatchAdapter],
        artifact_dir: Path,
        *,
        pricing: dict[str, ModelPrice] | None = None,
        base_poll_s: float = 15.0,
        max_poll_s: float = 300.0,
        lease_ttl_s: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.adapters = adapters
        self.artifact_dir = artifact_dir
        self.pricing = pricing or {}
        self.base_poll_s = base_poll_s
        self.max_poll_s = max_poll_s
        self.lease_ttl_s = lease_ttl_s
        self._clock = clock
        self._owner = f"bd-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    def _backoff_next(self, attempts: int, retry_after_s: float | None = None) -> float:
        now = self._clock()
        if retry_after_s is not None and retry_after_s > 0:
            return now + retry_after_s
        delay = min(self.max_poll_s, self.base_poll_s * (2 ** min(attempts, 6)))
        return now + delay * random.uniform(0.8, 1.2)

    async def tick(self) -> None:
        rows = self.store.fetch_actionable(self._clock())
        by_provider: dict[Provider, list[dict[str, Any]]] = {}
        for row in rows:
            by_provider.setdefault(Provider(row["provider"]), []).append(row)
        if not by_provider:
            return
        await asyncio.gather(
            *(self._advance_provider(prov, grp) for prov, grp in by_provider.items()),
            return_exceptions=True,
        )

    async def run_forever(self, stop_event: asyncio.Event, interval_s: float = 5.0) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(Exception):
                await self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=interval_s)

    async def _advance_provider(self, provider: Provider, rows: list[dict[str, Any]]) -> None:
        adapter = self.adapters.get(provider)
        if adapter is None:
            return
        for row in rows:
            bid = str(row["batch_id"])
            now = self._clock()
            if not self.store.claim_job(bid, self._owner, now + self.lease_ttl_s, now):
                continue
            try:
                await self._advance_one(adapter, row)
            except Exception as exc:  # noqa: BLE001
                log.warning("Batch %s (%s) transient error: %s", bid, provider.value, exc)
                attempts = int(row["poll_attempts"]) + 1
                with contextlib.suppress(Exception):
                    self.store.record_transient_error(
                        bid,
                        self._owner,
                        str(exc),
                        next_poll_at=self._backoff_next(attempts),
                    )
            finally:
                with contextlib.suppress(Exception):
                    self.store.release_lease(bid, self._owner)

    async def _advance_one(self, adapter: BatchAdapter, row: dict[str, Any]) -> None:
        bid = str(row["batch_id"])
        state = JobState(row["state"])
        job_dir = self.artifact_dir / bid
        if state in {JobState.DRAFT, JobState.UPLOADING, JobState.UPLOADED}:
            await self._handle_prepare_and_submit(adapter, row, state, job_dir)
        elif state in {JobState.SUBMITTING, JobState.SUBMISSION_UNKNOWN}:
            await self._handle_reconcile(adapter, row, state)
        elif state in {JobState.SUBMITTED, JobState.POLLING}:
            await self._handle_poll(adapter, row, job_dir)
        elif state == JobState.DOWNLOADING:
            status = await adapter.poll(str(row["remote_batch_id"]))
            await self._download_and_parse(adapter, row, status, job_dir)

    async def _handle_prepare_and_submit(
        self, adapter: BatchAdapter, row: dict[str, Any], state: JobState, job_dir: Path
    ) -> None:
        bid = str(row["batch_id"])
        jsonl_path = Path(row["input_jsonl_path"] or (job_dir / "input.jsonl"))
        if state in {JobState.DRAFT, JobState.UPLOADING}:
            items = self.store.load_items(bid)
            adapter.prepare_input(items, str(row["model"]), str(row["endpoint"]), jsonl_path)
            if adapter.requires_upload:
                self.store.transition(
                    bid, self._owner, JobState.UPLOADING, input_jsonl_path=str(jsonl_path)
                )
                self.store.transition(bid, self._owner, JobState.UPLOADED)
        self.store.transition(
            bid, self._owner, JobState.SUBMITTING, input_jsonl_path=str(jsonl_path)
        )
        remote_id, file_id = await adapter.submit(
            intent_id=str(row["intent_id"]),
            model=str(row["model"]),
            endpoint=str(row["endpoint"]),
            jsonl_path=jsonl_path,
            remote_file_id=row.get("remote_file_id"),
        )
        self.store.transition(
            bid,
            self._owner,
            JobState.SUBMITTED,
            remote_batch_id=remote_id,
            remote_file_id=file_id or row.get("remote_file_id"),
        )
        self.store.transition(
            bid, self._owner, JobState.POLLING, poll_attempts=0, next_poll_at=self._backoff_next(0)
        )

    async def _handle_reconcile(
        self, adapter: BatchAdapter, row: dict[str, Any], state: JobState
    ) -> None:
        bid = str(row["batch_id"])
        if state == JobState.SUBMITTING:
            self.store.transition(bid, self._owner, JobState.SUBMISSION_UNKNOWN)
        found = await adapter.reconcile(str(row["intent_id"]))
        if found:
            self.store.transition(
                bid,
                self._owner,
                JobState.POLLING,
                remote_batch_id=found,
                poll_attempts=0,
                next_poll_at=self._clock(),
            )
        else:
            self.store.record_transient_error(
                bid,
                self._owner,
                "submission unknown; awaiting reconcile",
                next_poll_at=self._clock() + 3600,
            )

    async def _handle_poll(self, adapter: BatchAdapter, row: dict[str, Any], job_dir: Path) -> None:
        bid = str(row["batch_id"])
        status = await adapter.poll(str(row["remote_batch_id"]))
        if not status.is_terminal:
            attempts = int(row["poll_attempts"]) + 1
            self.store.transition(
                bid,
                self._owner,
                JobState.POLLING,
                poll_attempts=attempts,
                next_poll_at=self._backoff_next(attempts, status.retry_after_s),
            )
            return
        self.store.transition(bid, self._owner, JobState.DOWNLOADING)
        await self._download_and_parse(adapter, row, status, job_dir)

    async def _download_and_parse(
        self,
        adapter: BatchAdapter,
        row: dict[str, Any],
        status: RemoteSnapshot,
        job_dir: Path,
    ) -> None:
        bid = str(row["batch_id"])
        self.store.renew_lease(bid, self._owner, self._clock() + self.lease_ttl_s)
        out_path, err_path, parsed = await adapter.fetch_and_parse(
            str(row["remote_batch_id"]), status, job_dir
        )
        price = self.pricing.get(str(row["model"]))
        scored = [
            (
                res,
                float(compute_item_cost(res.usage, price))
                if (price is not None and res.status == "succeeded")
                else 0.0,
            )
            for res in parsed
        ]
        succ = sum(1 for r, _ in scored if r.status == "succeeded")
        exp = sum(1 for r, _ in scored if r.status == "expired")
        fail = len(scored) - succ - exp
        terminal = (
            JobState.COMPLETED
            if (fail == 0 and exp == 0 and succ > 0)
            else JobState.PARTIAL_FAILED
            if succ > 0
            else JobState.EXPIRED
            if exp > 0 or status.remote_state in {"expired", "JOB_STATE_EXPIRED"}
            else JobState.FAILED
        )
        self.store.transition(
            bid,
            self._owner,
            terminal,
            output_path=str(out_path) if out_path else None,
            error_path=str(err_path) if err_path else None,
        )
        self.store.record_parsed_results(bid, self._owner, scored, now_ts=self._clock())
        if terminal in {JobState.COMPLETED, JobState.PARTIAL_FAILED, JobState.EXPIRED}:
            self.store.transition(bid, self._owner, JobState.PARSED)
        if fail > 0 or exp > 0:
            self.store.spawn_retry_batch(bid, self._owner)

    def gc_artifacts(self, *, older_than_s: float = 86400 * 14) -> int:
        """Delete raw JSONL files older than older_than_s while preserving SQLite rows."""
        if not self.artifact_dir.exists():
            return 0
        cutoff = self._clock() - older_than_s
        removed = 0
        for path in self.artifact_dir.rglob("*.jsonl"):
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
        return removed

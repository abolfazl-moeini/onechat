"""Async crash-safe BatchDaemon poller, reconciler, and artifact GC."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from .accounting import ModelPrice
from .adapters.base import BatchAdapter
from .artifacts import gc_artifacts as _gc_artifacts
from .models import JobState, ParsedItemResult, Provider, RemoteSnapshot
from .outcomes import TERMINAL_STATES, score_results, synthesize_missing, terminal_state
from .retry import backoff_next, extract_retry_after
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

    def _next_poll(self, attempts: int, retry_after_s: float | None = None) -> float:
        return backoff_next(
            self._clock(),
            attempts,
            base_poll_s=self.base_poll_s,
            max_poll_s=self.max_poll_s,
            retry_after_s=retry_after_s,
        )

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
            # The snapshot was read before the CAS claim; another worker may have advanced
            # the row in between. Never act on stale state (duplicate submit risk).
            fresh = self.store.get_job(bid)
            try:
                if fresh is not None:
                    await self._advance_one(adapter, fresh)
            except Exception as exc:  # noqa: BLE001
                log.warning("Batch %s (%s) transient error: %s", bid, provider.value, exc)
                attempts = int((fresh or row)["poll_attempts"]) + 1
                retry_after = extract_retry_after(exc)
                with contextlib.suppress(Exception):
                    self.store.record_transient_error(
                        bid,
                        self._owner,
                        str(exc),
                        next_poll_at=self._next_poll(attempts, retry_after),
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
        elif state in TERMINAL_STATES:
            await self._resume_terminal(adapter, row, job_dir)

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
            bid, self._owner, JobState.POLLING, poll_attempts=0, next_poll_at=self._next_poll(0)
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
            return
        if not getattr(adapter, "supports_reconcile", True):
            self.store.record_transient_error(
                bid,
                self._owner,
                "submission unknown; awaiting manual reconcile",
                next_poll_at=self._clock() + 3600,
            )
            return
        # Reconcile is authoritative for this provider: the write-ahead POST never landed.
        # Re-drive the upload/submit from UPLOADED instead of stranding the job forever.
        self.store.transition(bid, self._owner, JobState.UPLOADED, next_poll_at=self._clock())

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
                next_poll_at=self._next_poll(attempts, status.retry_after_s),
            )
            return
        self.store.transition(bid, self._owner, JobState.DOWNLOADING)
        await self._download_and_parse(adapter, row, status, job_dir)

    async def _resume_terminal(
        self, adapter: BatchAdapter, row: dict[str, Any], job_dir: Path
    ) -> None:
        """Finish a crash between a terminal state and PARSED; re-attach if results are lost."""
        bid = str(row["batch_id"])
        if not int(row["usage_recorded"]):
            status = await adapter.poll(str(row["remote_batch_id"]))
            await self._download_and_parse(adapter, row, status, job_dir, record_terminal=False)
            return
        self.store.transition(bid, self._owner, JobState.PARSED)
        self.store.spawn_retry_batch(bid, self._owner)

    @contextlib.asynccontextmanager
    async def _lease_heartbeat(self, bid: str) -> AsyncIterator[None]:
        """Keep the CAS lease alive while a large artifact streams for minutes."""

        async def beat() -> None:
            interval = max(0.01, self.lease_ttl_s / 3)
            while True:
                await asyncio.sleep(interval)
                self.store.renew_lease(bid, self._owner, self._clock() + self.lease_ttl_s)

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _fetch_with_lease(
        self,
        adapter: BatchAdapter,
        row: dict[str, Any],
        status: RemoteSnapshot,
        job_dir: Path,
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
        self.store.renew_lease(str(row["batch_id"]), self._owner, self._clock() + self.lease_ttl_s)
        async with self._lease_heartbeat(str(row["batch_id"])):
            return await adapter.fetch_and_parse(str(row["remote_batch_id"]), status, job_dir)

    async def _download_and_parse(
        self,
        adapter: BatchAdapter,
        row: dict[str, Any],
        status: RemoteSnapshot,
        job_dir: Path,
        *,
        record_terminal: bool = True,
    ) -> None:
        bid = str(row["batch_id"])
        out_path, err_path, parsed = await self._fetch_with_lease(adapter, row, status, job_dir)
        synthesize_missing(self.store, bid, status, parsed)
        scored = score_results(parsed, str(row["model"]), self.pricing)
        succ = sum(1 for r, _ in scored if r.status == "succeeded")
        exp = sum(1 for r, _ in scored if r.status == "expired")
        fail = len(scored) - succ - exp
        # Results are persisted before the terminal state: a crash in between leaves the job
        # in DOWNLOADING (re-downloadable), never terminal-but-unbilled.
        self.store.record_parsed_results(bid, self._owner, scored, now_ts=self._clock())
        if record_terminal:
            self.store.transition(
                bid,
                self._owner,
                terminal_state(succ, exp, fail, status),
                output_path=str(out_path) if out_path else None,
                error_path=str(err_path) if err_path else None,
            )
        self.store.transition(bid, self._owner, JobState.PARSED)
        if fail > 0 or exp > 0:
            self.store.spawn_retry_batch(bid, self._owner)

    def gc_artifacts(self, *, older_than_s: float = 86400 * 14) -> int:
        """Delete raw JSONL files older than older_than_s while preserving SQLite rows."""
        return _gc_artifacts(self.artifact_dir, now_ts=self._clock(), older_than_s=older_than_s)

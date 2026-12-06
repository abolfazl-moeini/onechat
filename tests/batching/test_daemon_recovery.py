"""Phase 3 TDD tests: BatchDaemon poller, crash recovery, provider isolation, and GC."""

from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal
from pathlib import Path

from onechat.batching.accounting import ModelPrice
from onechat.batching.models import (
    BatchItem,
    JobState,
    NormalizedUsage,
    ParsedItemResult,
    Provider,
    RemoteSnapshot,
)
from onechat.batching.poller import BatchDaemon
from onechat.batching.store import BatchStore
from onechat.store import Store


class FakeBatchAdapter:
    def __init__(
        self,
        *,
        requires_upload: bool = True,
        reconcile_id: str | None = None,
        poll_seq: list[RemoteSnapshot] | None = None,
        results: list[ParsedItemResult] | None = None,
        fail_poll: bool = False,
    ) -> None:
        self.requires_upload = requires_upload
        self.reconcile_id = reconcile_id
        self.poll_seq = list(poll_seq or [])
        self.results = list(results or [])
        self.fail_poll = fail_poll
        self.submit_calls = 0
        self.reconcile_calls = 0
        self.fetch_calls = 0
        self.cancel_calls = 0

    def prepare_input(
        self, items: list[BatchItem], model: str, endpoint: str, dest_path: Path
    ) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text("{}", encoding="utf-8")
        return dest_path

    async def submit(
        self,
        *,
        intent_id: str,
        model: str,
        endpoint: str,
        jsonl_path: Path,
        remote_file_id: str | None = None,
    ) -> tuple[str, str | None]:
        self.submit_calls += 1
        return f"rem-{intent_id[:8]}", ("file-1" if self.requires_upload else None)

    async def reconcile(self, intent_id: str) -> str | None:
        self.reconcile_calls += 1
        return self.reconcile_id

    async def poll(self, remote_batch_id: str) -> RemoteSnapshot:
        if self.fail_poll:
            raise RuntimeError("HTTP 503 Service Unavailable")
        if self.poll_seq:
            return self.poll_seq.pop(0)
        return RemoteSnapshot(remote_state="completed", is_terminal=True, succeeded_count=1)

    async def fetch_and_parse(
        self, remote_batch_id: str, status: RemoteSnapshot, artifact_dir: Path
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
        self.fetch_calls += 1
        out = artifact_dir / f"{remote_batch_id}.out.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text('{"ok":true}\n', encoding="utf-8")
        return out, None, list(self.results)

    async def cancel(self, remote_batch_id: str) -> None:
        self.cancel_calls += 1


def _items(n: int = 1) -> list[dict]:
    return [
        {
            "caller_custom_id": f"c-{i}",
            "messages": [{"role": "user", "content": f"q{i}"}],
            "max_tokens": 64,
        }
        for i in range(n)
    ]


def test_daemon_happy_path_and_usage_rollup(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1), run_id="r-1")
    item_key = bs.load_items(bid)[0].item_key

    adapter = FakeBatchAdapter(
        poll_seq=[
            RemoteSnapshot(remote_state="in_progress", is_terminal=False, retry_after_s=1.0),
            RemoteSnapshot(remote_state="completed", is_terminal=True, succeeded_count=1),
        ],
        results=[
            ParsedItemResult(
                item_key=item_key,
                status="succeeded",
                output_text="done!",
                finish_reason="stop",
                usage=NormalizedUsage(input_tokens=1_000_000, output_tokens=0),
            )
        ],
    )
    now_box = [100.0]
    pricing = {
        "gpt-5-mini": ModelPrice(
            provider=Provider.OPENAI,
            model="gpt-5-mini",
            input_per_m=Decimal("1.0"),
            output_per_m=Decimal("2.0"),
            batch_multiplier=Decimal("0.5"),
        )
    }
    daemon = BatchDaemon(
        bs,
        {Provider.OPENAI: adapter},
        tmp_path / "artifacts",
        pricing=pricing,
        base_poll_s=1.0,
        clock=lambda: now_box[0],
    )

    asyncio.run(daemon.tick())
    assert bs.get_job(bid)["state"] == JobState.POLLING.value
    assert adapter.submit_calls == 1

    now_box[0] = 102.0
    asyncio.run(daemon.tick())
    assert bs.get_job(bid)["state"] == JobState.POLLING.value
    now_box[0] = 104.0
    asyncio.run(daemon.tick())
    row = bs.get_job(bid)
    assert row["state"] == JobState.PARSED.value
    assert row["total_cost_usd"] == 0.5
    assert store.spend(since_ts=0.0, run_id="r-1") == 0.5
    store.close()


def test_crash_recovery_submitting_reconciles_without_resubmit(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    item_key = bs.load_items(bid)[0].item_key

    # Simulate process crash mid-SUBMITTING with expired lease
    assert bs.claim_job(bid, "dead-worker", lease_until=10.0, now_ts=1.0)
    bs.transition(bid, "dead-worker", JobState.UPLOADING)
    bs.transition(bid, "dead-worker", JobState.UPLOADED, remote_file_id="f-1")
    bs.transition(bid, "dead-worker", JobState.SUBMITTING)

    adapter = FakeBatchAdapter(
        reconcile_id="rem-recovered-99",
        poll_seq=[RemoteSnapshot(remote_state="completed", is_terminal=True, succeeded_count=1)],
        results=[ParsedItemResult(item_key=item_key, status="succeeded", output_text="ok")],
    )
    daemon = BatchDaemon(bs, {Provider.OPENAI: adapter}, tmp_path / "artifacts", clock=lambda: 50.0)

    asyncio.run(daemon.tick())
    assert adapter.reconcile_calls == 1
    assert adapter.submit_calls == 0  # NEVER double-submits!
    assert bs.get_job(bid)["remote_batch_id"] == "rem-recovered-99"

    asyncio.run(daemon.tick())
    assert bs.get_job(bid)["state"] == JobState.PARSED.value
    store.close()


def test_crash_recovery_uploading_and_downloading(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    item_key = bs.load_items(bid)[0].item_key

    assert bs.claim_job(bid, "dead-worker", lease_until=10.0, now_ts=1.0)
    bs.transition(bid, "dead-worker", JobState.UPLOADING)

    adapter = FakeBatchAdapter(
        poll_seq=[RemoteSnapshot(remote_state="completed", is_terminal=True, succeeded_count=1)],
        results=[ParsedItemResult(item_key=item_key, status="succeeded", output_text="ok")],
    )
    daemon = BatchDaemon(bs, {Provider.OPENAI: adapter}, tmp_path / "artifacts", clock=lambda: 50.0)
    # Reclaims UPLOADING -> submits -> POLLING
    asyncio.run(daemon.tick())
    assert bs.get_job(bid)["state"] == JobState.POLLING.value

    # Force DOWNLOADING crash with expired lease
    assert bs.claim_job(bid, "dead-2", lease_until=60.0, now_ts=55.0)
    bs.transition(bid, "dead-2", JobState.DOWNLOADING)

    daemon2 = BatchDaemon(
        bs, {Provider.OPENAI: adapter}, tmp_path / "artifacts", clock=lambda: 100.0
    )
    asyncio.run(daemon2.tick())
    assert bs.get_job(bid)["state"] == JobState.PARSED.value
    assert adapter.fetch_calls == 1
    store.close()


def test_provider_isolation_and_gc_artifacts(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    b_anth = bs.create_draft(Provider.ANTHROPIC, "claude-sonnet", _items(1))
    b_oai = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    oai_key = bs.load_items(b_oai)[0].item_key

    # Put Anthropic in POLLING with failing adapter
    assert bs.claim_job(b_anth, "w0", lease_until=10.0, now_ts=1.0)
    bs.transition(b_anth, "w0", JobState.SUBMITTING)
    bs.transition(b_anth, "w0", JobState.SUBMITTED, remote_batch_id="anth-1")
    bs.transition(b_anth, "w0", JobState.POLLING)
    bs.release_lease(b_anth, "w0")

    bad_anth = FakeBatchAdapter(requires_upload=False, fail_poll=True)
    good_oai = FakeBatchAdapter(
        poll_seq=[RemoteSnapshot(remote_state="completed", is_terminal=True, succeeded_count=1)],
        results=[ParsedItemResult(item_key=oai_key, status="succeeded", output_text="ok")],
    )
    art_dir = tmp_path / "artifacts"
    now_box = [50.0]
    daemon = BatchDaemon(
        bs,
        {Provider.ANTHROPIC: bad_anth, Provider.OPENAI: good_oai},
        art_dir,
        base_poll_s=1.0,
        clock=lambda: now_box[0],
    )
    asyncio.run(daemon.tick())  # draft -> polling for oai; anth fails gracefully
    now_box[0] = 60.0
    asyncio.run(daemon.tick())  # oai finishes PARSED despite anth outage
    assert bs.get_job(b_oai)["state"] == JobState.PARSED.value
    assert bs.get_job(b_anth)["poll_attempts"] >= 1

    # GC removes old artifact files while keeping DB row
    now_box[0] = time.time()
    for f in art_dir.rglob("*.jsonl"):
        os.utime(f, (now_box[0] - 86400 * 30, now_box[0] - 86400 * 30))
    removed = daemon.gc_artifacts(older_than_s=86400 * 14)
    assert removed >= 1
    assert bs.get_job(b_oai) is not None
    store.close()

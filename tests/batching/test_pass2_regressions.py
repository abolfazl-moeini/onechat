"""Pass 2 adversarial review regressions for onechat.batching (crash, lease, CLI, wire)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from router_fakes import fake_executors_factory
from typer.testing import CliRunner

import onechat.batching.cli as batch_cli
import onechat.cli as cli_module
from onechat.batching.models import (
    JobState,
    NormalizedUsage,
    ParsedItemResult,
    Provider,
    RemoteSnapshot,
)
from onechat.batching.poller import BatchDaemon
from onechat.batching.store import BatchStore
from onechat.sdk import AsfClient
from onechat.store import Store

FIXTURES = Path(__file__).parent / "fixtures"
RUNNER = CliRunner()


def _items(n: int = 1) -> list[dict[str, Any]]:
    return [
        {
            "caller_custom_id": f"c-{i}",
            "messages": [{"role": "user", "content": f"q{i}"}],
            "max_tokens": 64,
        }
        for i in range(n)
    ]


def _walk_to_polling(bs: BatchStore, bid: str, owner: str, remote: str = "rem-1") -> None:
    assert bs.claim_job(bid, owner, lease_until=9_000.0, now_ts=100.0)
    bs.transition(bid, owner, JobState.UPLOADING)
    bs.transition(bid, owner, JobState.UPLOADED, remote_file_id="file-1")
    bs.transition(bid, owner, JobState.SUBMITTING)
    bs.transition(bid, owner, JobState.SUBMITTED, remote_batch_id=remote)
    bs.transition(bid, owner, JobState.POLLING)


def _walk_to_downloading(bs: BatchStore, bid: str, owner: str, remote: str = "rem-1") -> None:
    _walk_to_polling(bs, bid, owner, remote)
    bs.transition(bid, owner, JobState.DOWNLOADING)


class _TerminalAdapter:
    """Reports a terminal batch and returns one succeeded item."""

    requires_upload = True

    def __init__(self, item_key: str, *, state: str = "completed") -> None:
        self.item_key = item_key
        self.state = state
        self.poll_calls = 0
        self.fetch_calls = 0

    def prepare_input(self, *_a: Any) -> Path:
        raise AssertionError("not called")

    async def submit(self, **_kw: Any) -> tuple[str, str | None]:
        raise AssertionError("not called")

    async def reconcile(self, _intent: str) -> str | None:
        raise AssertionError("not called")

    async def poll(self, _rem: str) -> RemoteSnapshot:
        self.poll_calls += 1
        return RemoteSnapshot(remote_state=self.state, is_terminal=True, succeeded_count=1)

    async def fetch_and_parse(
        self, _rem: str, _st: RemoteSnapshot, _art: Path
    ) -> tuple[None, None, list[ParsedItemResult]]:
        self.fetch_calls += 1
        return (
            None,
            None,
            [ParsedItemResult(item_key=self.item_key, status="succeeded", output_text="ok")],
        )

    async def cancel(self, _rem: str) -> None:
        return None


class _FlakySubmitAdapter:
    """A transient failure during submit must not strand the job forever."""

    requires_upload = True

    def __init__(self, *, supports_reconcile: bool = True) -> None:
        self.supports_reconcile = supports_reconcile
        self.submit_calls = 0
        self.reconcile_calls = 0

    def prepare_input(self, _items: list, _model: str, _endpoint: str, dest_path: Path) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text("{}\n", encoding="utf-8")
        return dest_path

    async def submit(self, **_kw: Any) -> tuple[str, str | None]:
        self.submit_calls += 1
        if self.submit_calls == 1:
            raise RuntimeError("HTTP 503 Service Unavailable")
        return "rem-recovered", "file-1"

    async def reconcile(self, _intent: str) -> str | None:
        self.reconcile_calls += 1
        return None

    async def poll(self, _rem: str) -> RemoteSnapshot:
        return RemoteSnapshot(remote_state="in_progress", is_terminal=False, retry_after_s=5.0)

    async def fetch_and_parse(self, *_a: Any) -> tuple[None, None, list[ParsedItemResult]]:
        return None, None, []

    async def cancel(self, _rem: str) -> None:
        return None


def test_crash_after_terminal_transition_is_finished_on_restart(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    item_key = bs.load_items(bid)[0].item_key
    _walk_to_downloading(bs, bid, "dead")
    bs.record_parsed_results(
        bid,
        "dead",
        [(ParsedItemResult(item_key=item_key, status="succeeded", output_text="ok"), 0.0)],
        now_ts=100.0,
    )
    # Crash window: terminal state committed, PARSED never reached.
    bs.transition(bid, "dead", JobState.COMPLETED)
    bs.release_lease(bid, "dead")

    adapter = _TerminalAdapter(item_key)
    daemon = BatchDaemon(bs, {Provider.OPENAI: adapter}, tmp_path / "art", clock=lambda: 9000.0)
    asyncio.run(daemon.tick())

    assert bs.get_job(bid)["state"] == JobState.PARSED.value
    assert adapter.fetch_calls == 0  # results already persisted: no re-download needed
    assert len(store._query("SELECT * FROM usage WHERE session_id=?", (bid,))) == 1
    store.close()


def test_terminal_state_without_persisted_results_is_reattached(tmp_path: Path) -> None:
    """Legacy/partial rows that reached a terminal state before results were written."""
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    item_key = bs.load_items(bid)[0].item_key
    _walk_to_downloading(bs, bid, "dead")
    bs.transition(bid, "dead", JobState.COMPLETED)
    bs.release_lease(bid, "dead")

    adapter = _TerminalAdapter(item_key)
    daemon = BatchDaemon(bs, {Provider.OPENAI: adapter}, tmp_path / "art", clock=lambda: 9000.0)
    asyncio.run(daemon.tick())

    assert bs.get_job(bid)["state"] == JobState.PARSED.value
    assert adapter.fetch_calls == 1
    assert len(store._query("SELECT * FROM usage WHERE session_id=?", (bid,))) == 1
    store.close()


def test_transient_submit_error_recovers_after_authoritative_reconcile_miss(
    tmp_path: Path,
) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    adapter = _FlakySubmitAdapter()
    now = [100.0]
    daemon = BatchDaemon(
        bs,
        {Provider.OPENAI: adapter},
        tmp_path / "art",
        base_poll_s=1.0,
        clock=lambda: now[0],
    )

    asyncio.run(daemon.tick())
    assert adapter.submit_calls == 1
    assert bs.get_job(bid)["state"] == JobState.SUBMITTING.value

    now[0] = 1000.0
    asyncio.run(daemon.tick())  # SUBMITTING -> SUBMISSION_UNKNOWN -> reconcile miss -> retry
    now[0] = 1001.0
    asyncio.run(daemon.tick())

    row = bs.get_job(bid)
    assert row["state"] == JobState.POLLING.value
    assert adapter.submit_calls == 2
    assert adapter.reconcile_calls == 1
    store.close()


def test_non_reconcilable_provider_is_never_resubmitted_blindly(tmp_path: Path) -> None:
    """Anthropic has no caller metadata: SUBMISSION_UNKNOWN must wait for manual reconcile."""
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.ANTHROPIC, "claude-sonnet", _items(1))
    adapter = _FlakySubmitAdapter(supports_reconcile=False)
    now = [100.0]
    daemon = BatchDaemon(
        bs,
        {Provider.ANTHROPIC: adapter},
        tmp_path / "art",
        base_poll_s=1.0,
        clock=lambda: now[0],
    )

    asyncio.run(daemon.tick())
    for tick in (1000.0, 5000.0, 9000.0):
        now[0] = tick
        asyncio.run(daemon.tick())

    assert adapter.submit_calls == 1  # never a blind re-POST
    assert bs.get_job(bid)["state"] == JobState.SUBMISSION_UNKNOWN.value
    store.close()


def test_stale_snapshot_after_lease_claim_does_not_resubmit(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    stale_rows = bs.fetch_actionable(100.0)
    assert [r["batch_id"] for r in stale_rows] == [bid]

    # Another worker advances the very same row before we win its released lease.
    _walk_to_polling(bs, bid, "other")
    bs.release_lease(bid, "other")

    adapter = _FlakySubmitAdapter()
    daemon = BatchDaemon(bs, {Provider.OPENAI: adapter}, tmp_path / "art", clock=lambda: 9000.0)
    asyncio.run(daemon._advance_provider(Provider.OPENAI, stale_rows))

    assert adapter.submit_calls == 0
    assert bs.get_job(bid)["state"] == JobState.POLLING.value
    store.close()


def test_download_heartbeat_renews_the_lease_while_streaming(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    item_key = bs.load_items(bid)[0].item_key
    _walk_to_downloading(bs, bid, "dead")
    bs.release_lease(bid, "dead")

    samples: list[float] = []

    class _SlowDownloadAdapter(_TerminalAdapter):
        async def fetch_and_parse(
            self, _rem: str, _st: RemoteSnapshot, _art: Path
        ) -> tuple[None, None, list[ParsedItemResult]]:
            samples.append(float(bs.get_job(bid)["lease_until"]))
            await asyncio.sleep(0.15)
            samples.append(float(bs.get_job(bid)["lease_until"]))
            return await super().fetch_and_parse(_rem, _st, _art)

    daemon = BatchDaemon(
        bs, {Provider.OPENAI: _SlowDownloadAdapter(item_key)}, tmp_path / "art", lease_ttl_s=0.05
    )
    asyncio.run(daemon.tick())

    assert len(samples) == 2
    assert samples[1] > samples[0] + 0.05, samples
    store.close()


def _cli_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsfClient:
    client = AsfClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    monkeypatch.setattr(batch_cli, "AsfClient", lambda **kw: client)
    monkeypatch.setattr(client, "close", lambda: None)
    return client


def test_watch_exits_for_a_completed_but_unparsed_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    bs = BatchStore(client.store)
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", _items(1))
    assert bs.claim_job(bid, "w", 9_000.0, 100.0)
    for state in (
        JobState.UPLOADING,
        JobState.UPLOADED,
        JobState.SUBMITTING,
        JobState.SUBMITTED,
        JobState.POLLING,
        JobState.DOWNLOADING,
        JobState.COMPLETED,
    ):
        bs.transition(bid, "w", state)
    bs.release_lease(bid, "w")

    def _must_not_sleep(_seconds: float) -> None:
        raise AssertionError("watch did not terminate on a terminal batch state")

    monkeypatch.setattr(batch_cli.time, "sleep", _must_not_sleep)
    res = RUNNER.invoke(cli_module.app, ["batch", "watch", bid])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] == "completed"


def test_cancel_from_submitting_is_a_clean_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    bs = BatchStore(client.store)
    bid = bs.create_draft(Provider.ANTHROPIC, "claude-sonnet", _items(1))
    assert bs.claim_job(bid, "w", 9_000.0, 100.0)
    bs.transition(bid, "w", JobState.SUBMITTING)
    bs.release_lease(bid, "w")

    res = RUNNER.invoke(cli_module.app, ["batch", "cancel", bid])
    assert res.exit_code == 0, res.output
    assert bs.get_job(bid)["state"] == JobState.CANCELLED.value


def test_cancel_of_an_already_terminal_job_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    bs = BatchStore(client.store)
    bid = bs.create_draft(Provider.ANTHROPIC, "claude-sonnet", _items(1))
    assert bs.claim_job(bid, "w", 9_000.0, 100.0)
    bs.transition(bid, "w", JobState.SUBMITTING)
    bs.transition(bid, "w", JobState.CANCELLED)
    bs.release_lease(bid, "w")

    res = RUNNER.invoke(cli_module.app, ["batch", "cancel", bid])
    assert res.exit_code == 0, res.output
    assert bs.get_job(bid)["state"] == JobState.CANCELLED.value


def test_harness_bridge_input_fixture_is_accepted_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    fixture = FIXTURES / "onechat_batch_bridge_input.jsonl"
    res = RUNNER.invoke(
        cli_module.app,
        [
            "batch",
            "submit",
            "--provider",
            "openai",
            "--model",
            "gpt-5-mini",
            "--input",
            str(fixture),
        ],
    )
    assert res.exit_code == 0, res.output
    bid = json.loads(res.stdout)["batch_ids"][0]
    item = BatchStore(client.store).load_items(bid)[0]
    assert item.caller_custom_id == "pkt:task-1"
    assert item.system == "You are a repository architecture compiler."
    assert item.max_tokens == 8192
    assert item.json_schema == {"type": "object", "properties": {"ok": {"type": "boolean"}}}


def test_harness_bridge_results_jsonl_shape_matches_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    bs = BatchStore(client.store)
    fixture = FIXTURES / "onechat_batch_bridge_input.jsonl"
    items = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]
    bid = bs.create_draft(Provider.OPENAI, "gpt-5-mini", items)
    item_key = bs.load_items(bid)[0].item_key
    _walk_to_downloading(bs, bid, "w")
    bs.record_parsed_results(
        bid,
        "w",
        [
            (
                ParsedItemResult(
                    item_key=item_key,
                    status="succeeded",
                    output_text='{"ok": true}',
                    finish_reason="stop",
                    usage=NormalizedUsage(input_tokens=1, output_tokens=1),
                ),
                0.0042,
            )
        ],
        now_ts=100.0,
    )
    bs.transition(bid, "w", JobState.COMPLETED)
    bs.transition(bid, "w", JobState.PARSED)
    bs.release_lease(bid, "w")

    res = RUNNER.invoke(cli_module.app, ["batch", "results", bid, "--jsonl"])
    assert res.exit_code == 0, res.output
    emitted = json.loads(res.stdout.strip())
    expected = json.loads((FIXTURES / "onechat_batch_bridge_results.jsonl").read_text())
    assert emitted == expected


def test_sdk_submit_batch_rejects_empty_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="empty"):
        client.submit_batch(Provider.OPENAI, "gpt-5-mini", [])


def test_cli_submit_empty_file_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_client(tmp_path, monkeypatch)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    res = RUNNER.invoke(
        cli_module.app,
        ["batch", "submit", "--provider", "openai", "--model", "m", "--input", str(empty)],
    )
    assert res.exit_code == 1
    assert "empty" in res.output.lower()


def test_sdk_submit_batch_rejects_duplicate_caller_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _cli_client(tmp_path, monkeypatch)
    items = [
        {"caller_custom_id": "dup", "messages": [{"role": "user", "content": "a"}]},
        {"caller_custom_id": "dup", "messages": [{"role": "user", "content": "b"}]},
    ]
    with pytest.raises(ValueError, match="[Dd]uplicate"):
        client.submit_batch(Provider.OPENAI, "gpt-5-mini", items)


def test_results_for_unknown_batch_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_client(tmp_path, monkeypatch)
    res = RUNNER.invoke(cli_module.app, ["batch", "results", "b_missing", "--jsonl"])
    assert res.exit_code == 1
    assert "Unknown batch_id" in res.output or "unknown" in res.output.lower()

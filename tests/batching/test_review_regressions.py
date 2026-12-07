"""Regression tests for code-review findings in onechat.batching."""

from __future__ import annotations

import asyncio
import email.message
import json
import os
import stat
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from router_fakes import fake_executors_factory
from typer.testing import CliRunner

import onechat.batching.cli as batch_cli
import onechat.cli as cli_module
from onechat.batching.adapters.anthropic import AnthropicBatchAdapter
from onechat.batching.adapters.gemini import GeminiDeveloperAdapter
from onechat.batching.adapters.openai import OpenAIBatchAdapter
from onechat.batching.models import (
    BatchItem,
    BatchLeaseLost,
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

RUNNER = CliRunner()


def test_record_parsed_results_does_not_double_count_cached_tokens() -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.OPENAI,
        "gpt-5-mini",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
    )
    items = bs.load_items(bid)
    assert bs.claim_job(bid, "w1", 999.0, 100.0)
    bs.transition(bid, "w1", JobState.UPLOADING)
    bs.transition(bid, "w1", JobState.UPLOADED)
    bs.transition(bid, "w1", JobState.SUBMITTING)
    bs.transition(bid, "w1", JobState.SUBMITTED, remote_batch_id="rem-1")
    bs.transition(bid, "w1", JobState.POLLING)
    bs.transition(bid, "w1", JobState.DOWNLOADING)
    bs.transition(bid, "w1", JobState.COMPLETED)

    # OpenAI: input_includes_cached=True, so 1000 input_tokens ALREADY includes 400 cached.
    res = ParsedItemResult(
        item_key=items[0].item_key,
        status="succeeded",
        output_text="ok",
        finish_reason="stop",
        usage=NormalizedUsage(
            input_tokens=1000,
            cached_input_tokens=400,
            output_tokens=200,
            reasoning_tokens=50,
            input_includes_cached=True,
        ),
    )
    bs.record_parsed_results(bid, "w1", [(res, 0.01)], now_ts=123.0)
    rows = store._query("SELECT * FROM usage WHERE session_id=?", (bid,))
    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 1000
    assert rows[0]["output_tokens"] == 250
    store.close()


def test_transition_rejects_invalid_column_name() -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.ANTHROPIC,
        "claude-sonnet-4-5",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
    )
    assert bs.claim_job(bid, "w1", 999.0, 100.0)
    with pytest.raises(ValueError, match="Unsupported"):
        bs.transition(bid, "w1", JobState.SUBMITTING, **{"state='failed', model": "evil"})
    store.close()


def test_spawn_retry_batch_raises_on_lease_loss_with_zero_orphans() -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.ANTHROPIC,
        "claude-sonnet-4-5",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
        retry_budget=2,
    )
    items = bs.load_items(bid)
    assert bs.claim_job(bid, "w1", 999.0, 100.0)
    bs.transition(bid, "w1", JobState.SUBMITTING)
    bs.transition(bid, "w1", JobState.SUBMITTED, remote_batch_id="rem-a")
    bs.transition(bid, "w1", JobState.POLLING)
    bs.transition(bid, "w1", JobState.DOWNLOADING)
    bs.transition(bid, "w1", JobState.EXPIRED)
    bs.record_parsed_results(
        bid,
        "w1",
        [(ParsedItemResult(item_key=items[0].item_key, status="expired"), 0.0)],
        now_ts=100.0,
    )
    bs.transition(bid, "w1", JobState.PARSED)

    # Another worker steals lease after expiry; w1 must raise BatchLeaseLost & create 0 children.
    assert bs.claim_job(bid, "w2", 2000.0, 1500.0)
    with pytest.raises(BatchLeaseLost):
        bs.spawn_retry_batch(bid, "w1")
    assert len(bs.list_jobs()) == 1
    store.close()


def test_prepare_input_uses_0600_perms_and_fetch_sanitizes_remote_id(tmp_path: Path) -> None:
    item = BatchItem(
        caller_custom_id="c1",
        item_key="it_1234567890abcdef",
        messages=[{"role": "user", "content": "secret prompt"}],
        system="sys",
    )
    for name, adapter in (
        ("openai", OpenAIBatchAdapter()),
        ("anthropic", AnthropicBatchAdapter()),
        ("gemini", GeminiDeveloperAdapter()),
    ):
        dest = tmp_path / name / "input.jsonl"
        adapter.prepare_input([item], "m", "/v1/chat/completions", dest)
        assert stat.S_IMODE(os.stat(dest.parent).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(dest).st_mode) == 0o600

    # Path traversal in remote_batch_id must stay inside artifact_dir.
    class _FakeResp:
        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def iter_bytes(self, chunk_size: int = 65536):
            yield (
                json.dumps(
                    {
                        "custom_id": "it_1234567890abcdef",
                        "response": {
                            "status_code": 200,
                            "body": {
                                "choices": [
                                    {"message": {"content": "ok"}, "finish_reason": "stop"}
                                ],
                                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                            },
                        },
                    }
                ).encode()
                + b"\n"
            )

    class _FakeClient:
        closed = False

        class files:
            class with_streaming_response:
                @staticmethod
                def content(_fid: str) -> _FakeResp:
                    return _FakeResp()

        async def close(self) -> None:
            self.closed = True

    fake_client = _FakeClient()
    oa = OpenAIBatchAdapter(client_factory=lambda: fake_client)
    art_dir = tmp_path / "artifacts"
    snap = RemoteSnapshot(
        remote_state="completed",
        is_terminal=True,
        output_refs=["file-1"],
    )
    out_p, _, parsed = asyncio.run(oa.fetch_and_parse("../../escape", snap, art_dir))
    assert out_p is not None
    assert out_p.resolve().is_relative_to(art_dir.resolve())
    assert len(parsed) == 1
    assert parsed[0].output_text == "ok"


def test_gemini_excludes_thought_parts_and_preserves_extra_params_and_system(
    tmp_path: Path,
) -> None:
    adapter = GeminiDeveloperAdapter()
    item = BatchItem(
        caller_custom_id="g1",
        item_key="it_abcdef123456",
        messages=[
            {"role": "system", "content": "inline system"},
            {"role": "user", "content": "solve"},
        ],
        system="top system",
        extra_params={"topP": 0.9},
    )
    dest = tmp_path / "gemini_in.jsonl"
    adapter.prepare_input([item], "gemini-2.5-pro", "", dest)
    row = json.loads(dest.read_text(encoding="utf-8").strip())
    assert row["request"]["generationConfig"]["topP"] == 0.9
    assert len(row["request"]["contents"]) == 1
    assert row["request"]["contents"][0]["role"] == "user"
    assert "inline system" in row["request"]["systemInstruction"]["parts"][0]["text"]

    parsed = adapter._parse_row(
        {
            "key": "it_abcdef123456",
            "response": {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal chain of thought"},
                                {"text": '{"answer": 42}'},
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 5,
                    "thoughtsTokenCount": 20,
                },
            },
        },
        "{}",
    )
    assert parsed.output_text == '{"answer": 42}'
    assert parsed.usage.reasoning_tokens == 20


def test_poller_synthesizes_missing_items_on_expired_batch_and_spawns_retry(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.OPENAI,
        "gpt-5-mini",
        [
            {"caller_custom_id": "item-1", "messages": [{"role": "user", "content": "one"}]},
            {"caller_custom_id": "item-2", "messages": [{"role": "user", "content": "two"}]},
        ],
        retry_budget=1,
    )
    items = bs.load_items(bid)
    assert bs.claim_job(bid, "seed", 999.0, 100.0)
    bs.transition(bid, "seed", JobState.UPLOADING)
    bs.transition(bid, "seed", JobState.UPLOADED)
    bs.transition(bid, "seed", JobState.SUBMITTING)
    bs.transition(bid, "seed", JobState.SUBMITTED, remote_batch_id="rem-exp")
    bs.transition(bid, "seed", JobState.POLLING, next_poll_at=0.0)
    bs.release_lease(bid, "seed")

    class _PartialExpiredAdapter:
        requires_upload = True

        def prepare_input(self, *_a: Any) -> Path:
            raise AssertionError("not called")

        async def submit(self, **_kw: Any) -> tuple[str, str | None]:
            raise AssertionError("not called")

        async def reconcile(self, _intent: str) -> str | None:
            return None

        async def poll(self, _rem: str) -> RemoteSnapshot:
            return RemoteSnapshot(remote_state="expired", is_terminal=True, output_refs=["f1"])

        async def fetch_and_parse(
            self, _rem: str, _st: RemoteSnapshot, _art: Path
        ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
            # Only item-1 is in the output file; item-2 was never completed before expiry!
            return (
                None,
                None,
                [
                    ParsedItemResult(
                        item_key=items[0].item_key,
                        status="succeeded",
                        output_text="done-1",
                        finish_reason="stop",
                    )
                ],
            )

        async def cancel(self, _rem: str) -> None:
            return None

    daemon = BatchDaemon(bs, {Provider.OPENAI: _PartialExpiredAdapter()}, tmp_path / "art")
    asyncio.run(daemon.tick())

    parent = bs.get_job(bid)
    assert parent is not None
    assert parent["state"] == JobState.RESUMED.value
    rows = {r["caller_custom_id"]: r for r in bs.load_results(bid)}
    assert rows["item-1"]["state"] == "succeeded"
    assert rows["item-2"]["state"] == "expired"

    children = [j for j in bs.list_jobs() if j["parent_batch_id"] == bid]
    assert len(children) == 1
    child_items = bs.load_items(children[0]["batch_id"])
    assert [it.caller_custom_id for it in child_items] == ["item-2"]
    store.close()


def test_poller_honors_retry_after_header_on_http_429(tmp_path: Path) -> None:
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.ANTHROPIC,
        "claude-sonnet-4-5",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
    )
    assert bs.claim_job(bid, "seed", 999.0, 100.0)
    bs.transition(bid, "seed", JobState.SUBMITTING)
    bs.transition(bid, "seed", JobState.SUBMITTED, remote_batch_id="rem-429")
    bs.transition(bid, "seed", JobState.POLLING, next_poll_at=0.0)
    bs.release_lease(bid, "seed")

    class _RateLimitedAdapter:
        requires_upload = False

        def prepare_input(self, *_a: Any) -> Path:
            raise AssertionError("not called")

        async def submit(self, **_kw: Any) -> tuple[str, str | None]:
            raise AssertionError("not called")

        async def reconcile(self, _intent: str) -> str | None:
            return None

        async def poll(self, _rem: str) -> RemoteSnapshot:
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "42"
            raise urllib.error.HTTPError(
                "https://api.anthropic.com/v1/messages/batches/rem-429",
                429,
                "Too Many Requests",
                hdrs,
                None,
            )

        async def fetch_and_parse(self, *_a: Any) -> tuple[None, None, list[ParsedItemResult]]:
            return None, None, []

        async def cancel(self, _rem: str) -> None:
            return None

    now = 1000.0
    daemon = BatchDaemon(
        bs,
        {Provider.ANTHROPIC: _RateLimitedAdapter()},
        tmp_path / "art",
        clock=lambda: now,
    )
    asyncio.run(daemon.tick())
    job = bs.get_job(bid)
    assert job is not None
    assert job["next_poll_at"] == pytest.approx(1042.0)
    store.close()


def test_cli_cancel_fails_when_lease_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = AsfClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    monkeypatch.setattr(batch_cli, "AsfClient", lambda **kw: client)
    monkeypatch.setattr(client, "close", lambda: None)

    bs = BatchStore(client.store)
    bid = bs.create_draft(
        Provider.OPENAI,
        "gpt-5-mini",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
    )
    assert bs.claim_job(bid, "other-worker", time.time() + 600.0, time.time())

    res = RUNNER.invoke(cli_module.app, ["batch", "cancel", bid])
    assert res.exit_code != 0
    assert bs.get_job(bid)["state"] == JobState.DRAFT.value


def test_sdk_submit_batch_enforces_preflight_max_cost_usd(tmp_path: Path) -> None:
    client = AsfClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    try:
        with pytest.raises(ValueError, match="max_cost_usd"):
            client.submit_batch(
                Provider.OPENAI,
                "gpt-5-mini",
                [
                    {
                        "caller_custom_id": "t1",
                        "messages": [{"role": "user", "content": "x" * 3000}],
                        "max_tokens": 100_000,
                    }
                ],
                max_cost_usd=0.0001,
                input_per_m=1.0,
                output_per_m=4.0,
            )
    finally:
        client.close()


def test_openai_reconcile_paginates_with_after_cursor() -> None:
    calls: list[dict[str, Any]] = []

    class _Item:
        def __init__(self, bid: str, intent: str) -> None:
            self.id = bid
            self.metadata = {"intent_id": intent}

    class _Page:
        def __init__(self, data: list[_Item], has_more: bool) -> None:
            self.data = data
            self.has_more = has_more

    class _Batches:
        async def list(self, **kw: Any) -> _Page:
            calls.append(kw)
            if kw.get("after") == "batch_1":
                return _Page([_Item("batch_2", "int_target")], has_more=False)
            return _Page([_Item("batch_1", "int_other")], has_more=True)

    class _Client:
        batches = _Batches()

    adapter = OpenAIBatchAdapter(client_factory=lambda: _Client())
    found = asyncio.run(adapter.reconcile("int_target"))
    assert found == "batch_2"
    assert len(calls) == 2
    assert calls[1].get("after") == "batch_1"


def test_gemini_reconcile_paginates_with_page_token(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def _fake_req(url: str, **_kw: Any) -> dict[str, Any]:
        urls.append(url)
        if "pageToken=tok2" in url:
            return {
                "operations": [{"name": "batches/found-2", "metadata": {"displayName": "int_gem"}}]
            }
        return {
            "operations": [{"name": "batches/other-1", "metadata": {"displayName": "int_x"}}],
            "nextPageToken": "tok2",
        }

    monkeypatch.setattr("onechat.batching.adapters.gemini.stdlib_json_request", _fake_req)
    adapter = GeminiDeveloperAdapter()
    found = asyncio.run(adapter.reconcile("int_gem"))
    assert found == "batches/found-2"
    assert len(urls) == 2
    assert "pageToken=tok2" in urls[1]


def test_gemini_upload_file_streams_file_handle_with_content_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jsonl = tmp_path / "in.jsonl"
    payload = b'{"key":"k1","request":{}}\n'
    jsonl.write_bytes(payload)
    seen: dict[str, Any] = {}

    class _Resp:
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def read(self) -> bytes:
            return b'{"file":{"name":"files/up-1"}}'

    class _Opener:
        def open(self, req: Any, timeout: float = 0) -> _Resp:
            seen["is_bytes"] = isinstance(req.data, (bytes, bytearray))
            seen["has_read"] = hasattr(req.data, "read")
            seen["content_length"] = req.get_header("Content-length")
            return _Resp()

    monkeypatch.setattr("urllib.request.build_opener", lambda *_a: _Opener())
    adapter = GeminiDeveloperAdapter()
    name = asyncio.run(adapter._upload_file(jsonl))
    assert name == "files/up-1"
    assert seen["is_bytes"] is False
    assert seen["has_read"] is True
    assert seen["content_length"] == str(len(payload))


def test_record_parsed_results_redacts_raw_response_json() -> None:
    secret = "sk-proj-RAWJSONSECRET1234567890ABCDEFGHIJ"
    store = Store(":memory:")
    bs = BatchStore(store)
    bid = bs.create_draft(
        Provider.OPENAI,
        "gpt-5-mini",
        [{"caller_custom_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
    )
    items = bs.load_items(bid)
    assert bs.claim_job(bid, "w1", 999.0, 100.0)
    res = ParsedItemResult(
        item_key=items[0].item_key,
        status="failed_terminal",
        error_code="401",
        error_message=f"bad key {secret}",
        raw_json=json.dumps({"error": f"invalid key {secret}"}),
    )
    bs.record_parsed_results(bid, "w1", [(res, 0.0)], now_ts=100.0)
    row = bs.load_results(bid)[0]
    assert secret not in (row["error_message"] or "")
    assert secret not in (row["raw_response_json"] or "")
    store.close()

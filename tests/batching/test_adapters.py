"""Phase 2 TDD tests: OpenAI, Anthropic, Gemini adapters + HTTPS/origin/redirect security."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import pytest

from onechat.batching.adapters.anthropic import AnthropicBatchAdapter
from onechat.batching.adapters.base import (
    BatchAdapter,
    atomic_stream_write,
    ensure_same_origin,
    validate_base_url,
)
from onechat.batching.adapters.gemini import GeminiDeveloperAdapter
from onechat.batching.adapters.openai import OpenAIBatchAdapter
from onechat.batching.models import BatchItem


def _item(cid: str = "task-1", key: str = "it_abc123") -> BatchItem:
    return BatchItem(
        caller_custom_id=cid,
        item_key=key,
        system="sys",
        messages=[{"role": "user", "content": "ping"}],
        max_tokens=128,
        temperature=0.0,
    )


def test_base_url_and_origin_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ONECHAT_ALLOW_INSECURE_HTTP", raising=False)
    assert validate_base_url("https://api.anthropic.com") == "https://api.anthropic.com"
    assert validate_base_url("http://127.0.0.1:8787") == "http://127.0.0.1:8787"
    with pytest.raises(ValueError, match="HTTPS"):
        validate_base_url("http://evil.example.com/v1")

    ensure_same_origin(
        "https://api.anthropic.com", "https://api.anthropic.com/v1/batches/1/results"
    )
    with pytest.raises(ValueError, match="origin mismatch"):
        ensure_same_origin("https://api.anthropic.com", "https://attacker.evil.com/steal")


def test_atomic_stream_write_0600_and_cleanup_on_error(tmp_path: Path) -> None:
    target = tmp_path / "secure" / "out.jsonl"
    atomic_stream_write(target, iter([b'{"a":1}\n', b'{"b":2}\n']))
    assert target.read_text(encoding="utf-8") == '{"a":1}\n{"b":2}\n'
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    bad_target = tmp_path / "secure" / "fail.jsonl"

    def broken_chunks():
        yield b"partial"
        raise OSError("network drop")

    with pytest.raises(OSError, match="network drop"):
        atomic_stream_write(bad_target, broken_chunks())
    assert not bad_target.exists()
    assert not (tmp_path / "secure" / "fail.jsonl.tmp").exists()


def test_openai_adapter_prepare_and_parse_out_of_order_and_length(tmp_path: Path) -> None:
    adapter = OpenAIBatchAdapter(api_key_env="OPENAI_API_KEY", base_url="https://api.openai.com/v1")
    assert isinstance(adapter, BatchAdapter)
    in_path = tmp_path / "in.jsonl"
    adapter.prepare_input(
        [_item("c1", "it_1"), _item("c2", "it_2")], "gpt-5-mini", "/v1/chat/completions", in_path
    )
    lines = [json.loads(line) for line in in_path.read_text(encoding="utf-8").splitlines()]
    assert [ln["custom_id"] for ln in lines] == ["it_1", "it_2"]
    assert lines[0]["body"]["model"] == "gpt-5-mini"

    out_path = tmp_path / "out.jsonl"
    err_path = tmp_path / "err.jsonl"
    out_path.write_text(
        json.dumps(
            {
                "custom_id": "it_2",
                "response": {
                    "status_code": 200,
                    "body": {
                        "choices": [{"message": {"content": "trunc"}, "finish_reason": "length"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
                    },
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "custom_id": "it_1",
                "response": {
                    "status_code": 200,
                    "body": {
                        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 40},
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    err_path.write_text(
        json.dumps({"custom_id": "it_3", "error": {"code": "batch_expired", "message": "expired"}})
        + "\n",
        encoding="utf-8",
    )

    parsed = {r.item_key: r for r in adapter.iter_parse_results(out_path, err_path)}
    assert parsed["it_1"].status == "succeeded"
    assert parsed["it_1"].usage.cached_input_tokens == 40
    assert parsed["it_2"].status == "retryable_after_modification"
    assert parsed["it_3"].status == "expired"


def test_anthropic_adapter_prepare_and_parse(tmp_path: Path) -> None:
    adapter = AnthropicBatchAdapter(api_key_env="ANTHROPIC_API_KEY")
    in_path = tmp_path / "anth_in.jsonl"
    adapter.prepare_input([_item("c1", "it_a1")], "claude-sonnet", "/v1/messages/batches", in_path)
    row = json.loads(in_path.read_text(encoding="utf-8").strip())
    assert row["custom_id"] == "it_a1"
    assert row["params"]["max_tokens"] == 128

    out_path = tmp_path / "anth_out.jsonl"
    out_path.write_text(
        json.dumps(
            {
                "custom_id": "it_a1",
                "result": {
                    "type": "succeeded",
                    "message": {
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "hello anthropic"}],
                        "usage": {
                            "input_tokens": 30,
                            "output_tokens": 12,
                            "cache_read_input_tokens": 100,
                            "cache_creation_input_tokens": 20,
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res = list(adapter.iter_parse_results(out_path, None))
    assert len(res) == 1
    assert res[0].status == "succeeded"
    assert res[0].output_text == "hello anthropic"
    assert res[0].usage.input_includes_cached is False
    assert res[0].usage.cached_input_tokens == 100


def test_gemini_adapter_prepare_and_parse_with_thoughts(tmp_path: Path) -> None:
    adapter = GeminiDeveloperAdapter(api_key_env="GEMINI_API_KEY")
    in_path = tmp_path / "gem_in.jsonl"
    adapter.prepare_input(
        [_item("c1", "it_g1")], "gemini-3.8-flash", "batchGenerateContent", in_path
    )
    row = json.loads(in_path.read_text(encoding="utf-8").strip())
    assert row["key"] == "it_g1"
    assert row["request"]["generationConfig"]["maxOutputTokens"] == 128

    out_path = tmp_path / "gem_out.jsonl"
    out_path.write_text(
        json.dumps(
            {
                "key": "it_g1",
                "response": {
                    "candidates": [
                        {"content": {"parts": [{"text": "gemini answer"}]}, "finishReason": "STOP"}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 50,
                        "candidatesTokenCount": 25,
                        "cachedContentTokenCount": 10,
                        "thoughtsTokenCount": 15,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res = list(adapter.iter_parse_results(out_path, None))
    assert len(res) == 1
    assert res[0].status == "succeeded"
    assert res[0].output_text == "gemini answer"
    assert res[0].usage.reasoning_tokens == 15

    # Verify protocol compliance in asyncio
    assert asyncio.iscoroutinefunction(adapter.submit)

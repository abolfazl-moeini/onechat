"""Anthropic Message Batches adapter using zero-extra-dep stdlib urllib.request."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..models import BatchItem, NormalizedUsage, ParsedItemResult, RemoteSnapshot
from .base import (
    atomic_stream_write,
    ensure_same_origin,
    safe_artifact_stem,
    stdlib_json_request,
    stdlib_stream_download,
    validate_base_url,
)


class AnthropicBatchAdapter:
    requires_upload = False
    # Anthropic batches carry no caller metadata, so a lost response cannot be reconciled
    # automatically; SUBMISSION_UNKNOWN waits for `onechat batch reconcile --remote-id`.
    supports_reconcile = False

    def __init__(
        self,
        *,
        api_key_env: str = "ANTHROPIC_API_KEY",
        base_url: str = "https://api.anthropic.com",
    ) -> None:
        self._api_key_env = api_key_env
        self._base_url = validate_base_url(base_url)

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": os.environ.get(self._api_key_env, "") or "unavailable",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def prepare_input(
        self, items: list[BatchItem], model: str, endpoint: str, dest_path: Path
    ) -> Path:
        def _lines() -> Iterator[bytes]:
            for item in items:
                params: dict[str, Any] = {
                    "model": model,
                    "max_tokens": max(1, item.max_tokens),
                    "messages": item.messages,
                }
                if item.system:
                    params["system"] = item.system
                if item.temperature is not None:
                    params["temperature"] = item.temperature
                params.update(item.extra_params)
                yield (
                    json.dumps({"custom_id": item.item_key, "params": params}, ensure_ascii=False)
                    + "\n"
                ).encode("utf-8")

        return atomic_stream_write(dest_path, _lines())

    async def submit(
        self,
        *,
        intent_id: str,
        model: str,
        endpoint: str,
        jsonl_path: Path,
        remote_file_id: str | None = None,
    ) -> tuple[str, str | None]:
        with jsonl_path.open("r", encoding="utf-8") as fh:
            requests_payload = [json.loads(line) for line in fh if line.strip()]
        data = await stdlib_json_request(
            f"{self._base_url}/v1/messages/batches",
            method="POST",
            headers=self._headers(),
            payload={"requests": requests_payload},
            timeout_s=120.0,
        )
        return str(data["id"]), None

    async def reconcile(self, intent_id: str) -> str | None:
        # Anthropic batches do not store caller metadata; operator must attach via CLI.
        return None

    async def poll(self, remote_batch_id: str) -> RemoteSnapshot:
        data = await stdlib_json_request(
            f"{self._base_url}/v1/messages/batches/{remote_batch_id}",
            method="GET",
            headers=self._headers(),
        )
        counts = data.get("request_counts", {})
        ended = data.get("processing_status") == "ended"
        results_url = data.get("results_url")
        return RemoteSnapshot(
            remote_state=str(data.get("processing_status", "")),
            is_terminal=ended,
            succeeded_count=counts.get("succeeded", 0),
            failed_count=counts.get("errored", 0) + counts.get("canceled", 0),
            expired_count=counts.get("expired", 0),
            output_refs=[results_url] if (ended and results_url) else [],
        )

    async def fetch_and_parse(
        self, remote_batch_id: str, status: RemoteSnapshot, artifact_dir: Path
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
        if not status.output_refs:
            return None, None, []
        url = status.output_refs[0]
        ensure_same_origin(self._base_url, url)
        out_path = artifact_dir / f"{safe_artifact_stem(remote_batch_id)}.out.jsonl"
        await stdlib_stream_download(url, out_path, headers=self._headers())
        return out_path, None, list(self.iter_parse_results(out_path, None))

    async def cancel(self, remote_batch_id: str) -> None:
        await stdlib_json_request(
            f"{self._base_url}/v1/messages/batches/{remote_batch_id}/cancel",
            method="POST",
            headers=self._headers(),
        )

    def iter_parse_results(
        self, output_path: Path | None, error_path: Path | None
    ) -> Iterator[ParsedItemResult]:
        if not output_path or not output_path.exists():
            return
        with output_path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                yield self._parse_row(json.loads(raw), raw.strip())

    @staticmethod
    def _parse_row(row: dict[str, Any], raw_str: str) -> ParsedItemResult:
        item_key = row["custom_id"]
        res = row["result"]
        rtype = res["type"]
        if rtype == "expired":
            return ParsedItemResult(
                item_key=item_key, status="expired", error_code="expired", raw_json=raw_str
            )
        if rtype != "succeeded":
            err = (res.get("error") or {}).get("error") or res.get("error") or {}
            etype = err.get("type", rtype)
            retryable = etype in {"overloaded_error", "rate_limit_error", "api_error"}
            return ParsedItemResult(
                item_key=item_key,
                status="failed_retryable" if retryable else "failed_terminal",
                error_code=etype,
                error_message=err.get("message"),
                raw_json=raw_str,
            )
        msg = res["message"]
        u = msg.get("usage") or {}
        text = "".join(b["text"] for b in msg.get("content", []) if b.get("type") == "text")
        stop = msg.get("stop_reason")
        usage = NormalizedUsage(
            input_tokens=u.get("input_tokens", 0),
            output_tokens=u.get("output_tokens", 0),
            cached_input_tokens=u.get("cache_read_input_tokens", 0),
            cache_write_tokens=u.get("cache_creation_input_tokens", 0),
            input_includes_cached=False,
        )
        st = "retryable_after_modification" if stop == "max_tokens" else "succeeded"
        return ParsedItemResult(
            item_key=item_key,
            status=st,
            output_text=text,
            finish_reason=stop,
            usage=usage,
            raw_json=raw_str,
        )

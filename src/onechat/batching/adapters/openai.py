"""OpenAI Batch API adapter (/v1/files + /v1/batches) with streaming downloads."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import openai

from ..models import BatchItem, NormalizedUsage, ParsedItemResult, RemoteSnapshot
from .base import atomic_stream_write, validate_base_url


class OpenAIBatchAdapter:
    requires_upload = True

    def __init__(
        self,
        *,
        api_key_env: str = "OPENAI_API_KEY",
        base_url: str = "https://api.openai.com/v1",
        client_factory: Any = None,
    ) -> None:
        self._api_key_env = api_key_env
        self._base_url = validate_base_url(base_url)
        self._client_factory = client_factory

    def _client(self) -> openai.AsyncOpenAI:
        if self._client_factory is not None:
            return self._client_factory()
        key = os.environ.get(self._api_key_env, "") or "unavailable"
        return openai.AsyncOpenAI(base_url=self._base_url, api_key=key, max_retries=0)

    def prepare_input(
        self, items: list[BatchItem], model: str, endpoint: str, dest_path: Path
    ) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with dest_path.open("w", encoding="utf-8") as fh:
            for item in items:
                msgs = list(item.messages)
                if item.system:
                    msgs.insert(0, {"role": "system", "content": item.system})
                body: dict[str, Any] = {
                    "model": model,
                    "messages": msgs,
                    "max_completion_tokens": item.max_tokens,
                }
                if item.temperature is not None:
                    body["temperature"] = item.temperature
                if item.json_schema:
                    body["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "structured_output",
                            "strict": True,
                            "schema": item.json_schema,
                        },
                    }
                body.update(item.extra_params)
                line = {"custom_id": item.item_key, "method": "POST", "url": endpoint, "body": body}
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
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
        client = self._client()
        file_id = remote_file_id
        if not file_id:
            with jsonl_path.open("rb") as fh:
                uploaded = await client.files.create(file=fh, purpose="batch")
            file_id = uploaded.id
        batch = await client.batches.create(
            input_file_id=file_id,
            endpoint=endpoint,
            completion_window="24h",
            metadata={"intent_id": intent_id},
        )
        return batch.id, file_id

    async def reconcile(self, intent_id: str) -> str | None:
        page = await self._client().batches.list(limit=50)
        for batch in page.data:
            if (batch.metadata or {}).get("intent_id") == intent_id:
                return batch.id
        return None

    async def poll(self, remote_batch_id: str) -> RemoteSnapshot:
        b = await self._client().batches.retrieve(remote_batch_id)
        terminal = b.status in {"completed", "failed", "expired", "cancelled"}
        counts = b.request_counts
        return RemoteSnapshot(
            remote_state=b.status,
            is_terminal=terminal,
            succeeded_count=counts.completed if counts else 0,
            failed_count=counts.failed if counts else 0,
            output_refs=[b.output_file_id] if b.output_file_id else [],
            error_refs=[b.error_file_id] if b.error_file_id else [],
        )

    async def fetch_and_parse(
        self, remote_batch_id: str, status: RemoteSnapshot, artifact_dir: Path
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
        client = self._client()
        out_path = err_path = None
        if status.output_refs:
            out_path = artifact_dir / f"{remote_batch_id}.out.jsonl"
            async with client.files.with_streaming_response.content(status.output_refs[0]) as resp:
                data = await resp.read()
            atomic_stream_write(out_path, iter([data]))
        if status.error_refs:
            err_path = artifact_dir / f"{remote_batch_id}.err.jsonl"
            async with client.files.with_streaming_response.content(status.error_refs[0]) as resp:
                data = await resp.read()
            atomic_stream_write(err_path, iter([data]))
        return out_path, err_path, list(self.iter_parse_results(out_path, err_path))

    async def cancel(self, remote_batch_id: str) -> None:
        await self._client().batches.cancel(remote_batch_id)

    def iter_parse_results(
        self, output_path: Path | None, error_path: Path | None
    ) -> Iterator[ParsedItemResult]:
        for path, is_err in ((output_path, False), (error_path, True)):
            if not path or not path.exists():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    if not raw.strip():
                        continue
                    yield self._parse_row(json.loads(raw), raw.strip(), is_err)

    @staticmethod
    def _parse_row(row: dict[str, Any], raw_str: str, is_err: bool) -> ParsedItemResult:
        item_key = row["custom_id"]
        err = row.get("error")
        resp = row.get("response") or {}
        code_num = resp.get("status_code", 0)
        if err or is_err or code_num >= 400:
            code = str((err or {}).get("code") or code_num)
            msg = (err or {}).get("message") or json.dumps(resp.get("body", {}))
            if code == "batch_expired":
                st = "expired"
            elif code_num in {408, 429, 500, 502, 503, 504}:
                st = "failed_retryable"
            else:
                st = "failed_terminal"
            return ParsedItemResult(
                item_key=item_key, status=st, error_code=code, error_message=msg, raw_json=raw_str
            )

        body = resp.get("body", {})
        choice = (body.get("choices") or [{}])[0]
        finish = choice.get("finish_reason")
        text = (choice.get("message") or {}).get("content")
        u = body.get("usage") or {}
        usage = NormalizedUsage(
            input_tokens=u.get("prompt_tokens", u.get("input_tokens", 0)),
            output_tokens=u.get("completion_tokens", u.get("output_tokens", 0)),
            cached_input_tokens=(u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            reasoning_tokens=(u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
            input_includes_cached=True,
            service_tier=body.get("service_tier"),
        )
        st = "retryable_after_modification" if finish == "length" else "succeeded"
        return ParsedItemResult(
            item_key=item_key,
            status=st,
            output_text=text,
            finish_reason=finish,
            usage=usage,
            raw_json=raw_str,
        )

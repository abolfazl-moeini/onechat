"""Gemini Developer Batch API adapter using zero-extra-dep stdlib urllib.request."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..models import BatchItem, NormalizedUsage, ParsedItemResult, RemoteSnapshot
from .base import (
    _NoRedirectHandler,
    atomic_stream_write,
    ensure_same_origin,
    safe_artifact_stem,
    stdlib_json_request,
    stdlib_stream_download,
    validate_base_url,
)

GEMINI_TERMINAL = {
    "JOB_STATE_SUCCEEDED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
}


class GeminiDeveloperAdapter:
    requires_upload = True
    supports_reconcile = True

    def __init__(
        self,
        *,
        api_key_env: str = "GEMINI_API_KEY",
        base_url: str = "https://generativelanguage.googleapis.com",
    ) -> None:
        self._api_key_env = api_key_env
        self._base_url = validate_base_url(base_url)

    def _headers(self) -> dict[str, str]:
        return {
            "x-goog-api-key": os.environ.get(self._api_key_env, "") or "unavailable",
            "content-type": "application/json",
        }

    def prepare_input(
        self, items: list[BatchItem], model: str, endpoint: str, dest_path: Path
    ) -> Path:
        def _lines() -> Iterator[bytes]:
            for item in items:
                sys_parts: list[str] = [item.system] if item.system else []
                contents: list[dict[str, Any]] = []
                for m in item.messages:
                    role = str(m.get("role", "user"))
                    text = str(m.get("content", ""))
                    if role == "system":
                        if text:
                            sys_parts.append(text)
                        continue
                    contents.append(
                        {
                            "role": "model" if role == "assistant" else "user",
                            "parts": [{"text": text}],
                        }
                    )
                gen_cfg: dict[str, Any] = {"maxOutputTokens": item.max_tokens}
                if item.temperature is not None:
                    gen_cfg["temperature"] = item.temperature
                if item.json_schema:
                    gen_cfg["responseMimeType"] = "application/json"
                    gen_cfg["responseJsonSchema"] = item.json_schema
                if item.extra_params:
                    gen_cfg.update(item.extra_params)
                req: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
                if sys_parts:
                    req["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
                yield (
                    json.dumps({"key": item.item_key, "request": req}, ensure_ascii=False) + "\n"
                ).encode("utf-8")

        return atomic_stream_write(dest_path, _lines())

    async def _upload_file(self, jsonl_path: Path) -> str:
        size = jsonl_path.stat().st_size
        headers = {
            "x-goog-api-key": os.environ.get(self._api_key_env, "") or "unavailable",
            "Content-Type": "application/jsonl",
            "Content-Length": str(size),
            "X-Goog-Upload-Protocol": "raw",
        }
        opener = urllib.request.build_opener(_NoRedirectHandler())

        def _do() -> str:
            with jsonl_path.open("rb") as fh:
                req = urllib.request.Request(
                    f"{self._base_url}/upload/v1beta/files",
                    data=fh,
                    method="POST",
                    headers=headers,
                )
                with opener.open(req, timeout=120.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            return str((data.get("file") or data)["name"])

        return await asyncio.to_thread(_do)

    async def submit(
        self,
        *,
        intent_id: str,
        model: str,
        endpoint: str,
        jsonl_path: Path,
        remote_file_id: str | None = None,
    ) -> tuple[str, str | None]:
        file_id = remote_file_id or await self._upload_file(jsonl_path)
        payload = {
            "batch": {
                "displayName": intent_id,
                "inputConfig": {"fileName": file_id},
            }
        }
        data = await stdlib_json_request(
            f"{self._base_url}/v1beta/models/{model}:batchGenerateContent",
            method="POST",
            headers=self._headers(),
            payload=payload,
            timeout_s=120.0,
        )
        return str(data["name"]), file_id

    async def reconcile(self, intent_id: str, *, max_pages: int = 10) -> str | None:
        token: str | None = None
        for _ in range(max_pages):
            qs = "pageSize=100"
            if token:
                qs += f"&pageToken={urllib.parse.quote(token, safe='')}"
            data = await stdlib_json_request(
                f"{self._base_url}/v1beta/batches?{qs}",
                method="GET",
                headers=self._headers(),
            )
            for job in data.get("operations", []):
                meta = job.get("metadata") or {}
                if meta.get("displayName") == intent_id or job.get("displayName") == intent_id:
                    return str(job["name"])
            token = data.get("nextPageToken")
            if not token:
                break
        return None

    async def poll(self, remote_batch_id: str) -> RemoteSnapshot:
        data = await stdlib_json_request(
            f"{self._base_url}/v1beta/{remote_batch_id}",
            method="GET",
            headers=self._headers(),
        )
        meta = data.get("metadata") or data
        state = str(meta.get("state", ""))
        dest = (data.get("response") or {}).get("responsesFile") or (meta.get("dest") or {}).get(
            "fileName"
        )
        return RemoteSnapshot(
            remote_state=state,
            is_terminal=bool(data.get("done")) or state in GEMINI_TERMINAL,
            output_refs=[str(dest)] if dest else [],
        )

    async def fetch_and_parse(
        self, remote_batch_id: str, status: RemoteSnapshot, artifact_dir: Path
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]:
        if not status.output_refs:
            return None, None, []
        ref = status.output_refs[0]
        url = (
            ref
            if ref.startswith("http")
            else f"{self._base_url}/download/v1beta/{ref}:download?alt=media"
        )
        ensure_same_origin(self._base_url, url)
        out_path = artifact_dir / f"{safe_artifact_stem(remote_batch_id)}.out.jsonl"
        await stdlib_stream_download(url, out_path, headers=self._headers())
        return out_path, None, list(self.iter_parse_results(out_path, None))

    async def cancel(self, remote_batch_id: str) -> None:
        await stdlib_json_request(
            f"{self._base_url}/v1beta/{remote_batch_id}:cancel",
            method="POST",
            headers=self._headers(),
            payload={},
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
        item_key = row["key"]
        if "status" in row and "response" not in row:
            err = row["status"]
            code = str(err.get("code", ""))
            retryable = code in {"4", "8", "13", "14"}
            return ParsedItemResult(
                item_key=item_key,
                status="failed_retryable" if retryable else "failed_terminal",
                error_code=code,
                error_message=err.get("message"),
                raw_json=raw_str,
            )
        resp = row.get("response") or {}
        cand = (resp.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
        finish = cand.get("finishReason")
        u = resp.get("usageMetadata") or {}
        usage = NormalizedUsage(
            input_tokens=u.get("promptTokenCount", 0),
            output_tokens=u.get("candidatesTokenCount", 0),
            cached_input_tokens=u.get("cachedContentTokenCount", 0),
            reasoning_tokens=u.get("thoughtsTokenCount", 0),
            input_includes_cached=True,
        )
        st = "retryable_after_modification" if finish == "MAX_TOKENS" else "succeeded"
        return ParsedItemResult(
            item_key=item_key,
            status=st,
            output_text=text,
            finish_reason=finish,
            usage=usage,
            raw_json=raw_str,
        )

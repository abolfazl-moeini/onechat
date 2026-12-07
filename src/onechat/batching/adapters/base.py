"""Base BatchAdapter Protocol (6 methods), HTTPS/origin validation, and 0600 atomic streaming."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse

from ..models import BatchItem, ParsedItemResult, RemoteSnapshot

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_INSECURE_TRUE = {"1", "true", "yes", "on"}
_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def safe_artifact_stem(remote_batch_id: str) -> str:
    """Sanitize a remote batch ID into a single-segment filename stem (no path traversal)."""
    cleaned = _SAFE_STEM_RE.sub("_", remote_batch_id.replace("/", "_").replace("\\", "_"))
    cleaned = cleaned.strip("._") or "batch"
    return cleaned[:120]


@runtime_checkable
class BatchAdapter(Protocol):
    """6-method Batch API provider adapter contract (Rule 6: <= 7 methods)."""

    requires_upload: bool
    supports_reconcile: bool

    def prepare_input(
        self, items: list[BatchItem], model: str, endpoint: str, dest_path: Path
    ) -> Path: ...

    async def submit(
        self,
        *,
        intent_id: str,
        model: str,
        endpoint: str,
        jsonl_path: Path,
        remote_file_id: str | None = None,
    ) -> tuple[str, str | None]: ...

    async def reconcile(self, intent_id: str) -> str | None: ...

    async def poll(self, remote_batch_id: str) -> RemoteSnapshot: ...

    async def fetch_and_parse(
        self, remote_batch_id: str, status: RemoteSnapshot, artifact_dir: Path
    ) -> tuple[Path | None, Path | None, list[ParsedItemResult]]: ...

    async def cancel(self, remote_batch_id: str) -> None: ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, f"Refusing 3xx redirect to {newurl!r}", headers, fp
        )


def validate_base_url(base_url: str) -> str:
    """Enforce HTTPS unless loopback or ONECHAT_ALLOW_INSECURE_HTTP=1."""
    cleaned = base_url.rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    allow_http = os.environ.get("ONECHAT_ALLOW_INSECURE_HTTP", "").strip().lower() in _INSECURE_TRUE
    if parsed.scheme == "http" and (
        (parsed.hostname or "").lower() in _LOOPBACK_HOSTS or allow_http
    ):
        return cleaned
    raise ValueError(f"Batch base_url must use HTTPS (got {base_url!r})")


def ensure_same_origin(base_url: str, target_url: str) -> None:
    """Prevent credential exfiltration by verifying scheme, host, and port match base_url."""
    b = urlparse(base_url)
    t = urlparse(target_url)
    b_port = b.port or (443 if b.scheme == "https" else 80)
    t_port = t.port or (443 if t.scheme == "https" else 80)
    if (b.scheme, (b.hostname or "").lower(), b_port) != (
        t.scheme,
        (t.hostname or "").lower(),
        t_port,
    ):
        raise ValueError(f"URL origin mismatch: {target_url!r} != {base_url!r}")


def atomic_stream_write(target: Path, chunks: Iterator[bytes]) -> Path:
    """Stream chunks to 0600 .tmp file in 0700 directory, fsync, and os.replace atomically."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target.parent, 0o700)
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                for chunk in chunks:
                    if chunk:
                        fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            raise
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise
    return target


async def stdlib_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Perform a non-redirecting JSON HTTP request using stdlib urllib.request."""
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirectHandler())

    def _do() -> dict[str, Any]:
        with opener.open(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return await asyncio.to_thread(_do)


async def stdlib_stream_download(
    url: str,
    target: Path,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 300.0,
) -> Path:
    """Stream a remote file in 64 KiB chunks directly to an atomic 0600 file."""
    req = urllib.request.Request(url, method="GET", headers=headers or {})
    opener = urllib.request.build_opener(_NoRedirectHandler())

    def _do() -> Path:
        with opener.open(req, timeout=timeout_s) as resp:

            def _chunks() -> Iterator[bytes]:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    yield chunk

            return atomic_stream_write(target, _chunks())

    return await asyncio.to_thread(_do)

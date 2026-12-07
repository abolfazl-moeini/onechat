"""Retry-After extraction and jittered backoff for batch scheduling."""

from __future__ import annotations

import contextlib
import random
from datetime import UTC, datetime

from ..executors.api import _duration_header_seconds
from ..quota import parse_retry_after


def extract_retry_after(exc: Exception) -> float | None:
    """Extract Retry-After seconds from HTTPError/SDK response headers or error text."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        ms = headers.get("retry-after-ms") or headers.get("Retry-After-Ms")
        if ms is not None:
            with contextlib.suppress(ValueError, TypeError):
                val = float(ms) / 1000.0
                if val > 0:
                    return val
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw:
            parsed = _duration_header_seconds(str(raw))
            if parsed is not None and parsed > 0:
                return parsed
    text_delay = parse_retry_after(str(exc), datetime.now(UTC))
    return float(text_delay) if text_delay is not None and text_delay > 0 else None


def backoff_next(
    now: float,
    attempts: int,
    *,
    base_poll_s: float,
    max_poll_s: float,
    retry_after_s: float | None = None,
) -> float:
    """Honor Retry-After, otherwise jittered exponential backoff capped at max_poll_s."""
    if retry_after_s is not None and retry_after_s > 0:
        return now + retry_after_s
    delay = min(max_poll_s, base_poll_s * (2 ** min(attempts, 6)))
    return now + delay * random.uniform(0.8, 1.2)

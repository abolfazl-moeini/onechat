"""ApiExecutor (Plan 02 §6.3 / T08): OpenAI-compatible API backends via the openai SDK.

Async end-to-end; the client cache is keyed by (running loop, key hash) so per-call
asyncio.run loops and rotated env keys always get a live client. One wall-clock
asyncio.timeout covers create + stream consumption; EVERY exception becomes a value.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import inspect
import math
import os
import re
import time
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import openai

from ..contracts import Event, ExecutorSpec, OnEvent, Stop, TurnRequest, TurnResult, Usage
from ..model_match import sanitize_served_model, served_model_reason
from ..quota import parse_retry_after
from ..redact import make_diagnostic_redactor, make_redactor
from ..transport import classify_transport_error

_GROQ_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(h|ms|m|s)")  # longest unit first: ms before m
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
MAX_API_TEXT_CHARS = 4 * 1024 * 1024


def _stamp_served(result: TurnResult, served: str | None, had: bool | None) -> TurnResult:
    return result.model_copy(
        update={
            "served_model": served,
            "served_model_reason": served_model_reason(served, had_model_call=had),
        }
    )


def _exc_had_call(exc: Exception, result: TurnResult) -> bool | None:
    if result.text or result.usage.output_tokens > 0:
        return True
    if result.error_kind == "pre_send_transient" or isinstance(exc, openai.APIConnectionError):
        return False
    return None


def _valid_cost(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return val if math.isfinite(val) and val >= 0 else None


def _cached_tokens(usage: object) -> int:
    details = getattr(usage, "prompt_tokens_details", None)
    raw = getattr(details, "cached_tokens", 0)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def default_openai_factory(spec: ExecutorSpec) -> object:
    # A missing key must not explode at construction: available() reports that honestly.
    # The placeholder makes any accidental call fail closed with an auth error.
    key = os.environ.get(spec.api_key_env or "", "") or "unavailable"
    return openai.AsyncOpenAI(base_url=spec.base_url, api_key=key, max_retries=0)


def _groq_duration_seconds(raw: str) -> float | None:
    """Groq-style durations: '1m2.5s', '250ms', '1h30m'. None when no unit pairs match."""
    total = 0.0
    matched = False
    for number, unit in _GROQ_DURATION_RE.findall(raw):
        total += float(number) * _UNIT_SECONDS[unit]
        matched = True
    return total if matched else None


def _duration_header_seconds(raw: str) -> float | None:
    """Retry-after header value: plain float, Groq duration, or an HTTP-date."""
    text = raw.strip()
    try:
        return float(text)
    except ValueError:
        pass
    groq = _groq_duration_seconds(text)
    if groq is not None:
        return groq
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta = (when - datetime.now(UTC)).total_seconds()
    return delta if delta >= 0 else None


class ApiExecutor:
    """One OpenAI-compatible API backend. run() never raises for backend problems."""

    def __init__(
        self,
        spec: ExecutorSpec,
        client_factory: Callable[[ExecutorSpec], object] = default_openai_factory,
    ) -> None:
        self.spec = spec
        self._client_factory = client_factory
        self._client: object | None = None
        self._loop_ref: weakref.ref | None = None
        self._key_hash: str = ""
        self._key_snapshots: set[str] = set()
        self._stale_clients: list[object] = []
        self._remember_key()
        self._redact = self._make_redactor()
        self._public_redact = self._make_public_redactor()

    def _remember_key(self) -> None:
        key = os.environ.get(self.spec.api_key_env or "") or ""
        if key:
            self._key_snapshots.add(key)

    def _make_redactor(self) -> Callable[[str], str]:
        return make_diagnostic_redactor(
            [self.spec.api_key_env] if self.spec.api_key_env else [], self._key_snapshots
        )

    def _make_public_redactor(self) -> Callable[[str], str]:
        return make_redactor(
            [self.spec.api_key_env] if self.spec.api_key_env else [], self._key_snapshots
        )

    def available(self) -> bool:
        return bool(os.environ.get(self.spec.api_key_env or ""))

    def _client_for_loop(self) -> object:
        """Fresh client per (live loop, key hash): async clients bind to one loop (T08).
        The loop is held by weakref identity — id() alone can alias a freed loop."""
        old_ref = self._loop_ref
        try:
            loop = asyncio.get_running_loop()
            new_ref: weakref.ref | None = weakref.ref(loop)
        except RuntimeError:
            loop, new_ref = None, None
        same_loop = loop is not None and old_ref is not None and old_ref() is loop
        self._remember_key()
        key_hash = self._current_key_hash()
        if self._client is None or not same_loop or self._key_hash != key_hash:
            if self._client is not None:
                self._retire_client(self._client)
            self._client = self._client_factory(self.spec)
            self._redact = self._make_redactor()
            self._public_redact = self._make_public_redactor()
        self._loop_ref = new_ref
        self._key_hash = key_hash
        return self._client

    def _current_key_hash(self) -> str:
        key = os.environ.get(self.spec.api_key_env or "") or ""
        proxies = [
            os.environ.get(name, "")
            for name in (
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
                "no_proxy",
            )
        ]
        return hashlib.sha256("\0".join([key, *proxies]).encode("utf-8")).hexdigest()

    async def run(self, req: TurnRequest, on_event: OnEvent | None = None) -> TurnResult:
        start = time.monotonic()
        state: dict[str, Any] = {
            "texts": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": None,
            "cache_read": 0,
            "record_id": None,
            "served": None,
        }
        try:
            async with asyncio.timeout(req.timeout_s):  # wall clock over create+consume
                stream = await self._create_with_fallback(req)
                return await self._consume(stream, on_event, start, req, state)
        except Exception as exc:  # noqa: BLE001 - Plan 02 §2: run() never raises
            partial_text = self._public_redact("".join(state["texts"]))
            partial_usage = self._usage(
                state["input_tokens"],
                state["output_tokens"],
                state["cost_usd"],
                state["cache_read"],
                state["record_id"],
            )
            result = self._classify_exception(exc, start, text=partial_text, usage=partial_usage)
            served = state["served"]
            had = (
                True
                if (state["texts"] or state["output_tokens"] > 0)
                else _exc_had_call(exc, result)
            )
            return _stamp_served(result, served, had)

    def _classify_exception(
        self,
        exc: Exception,
        start: float,
        *,
        text: str = "",
        usage: Usage | None = None,
    ) -> TurnResult:
        """Classify raw diagnostics before redacting the returned error."""
        if (
            isinstance(exc, openai.APIConnectionError)
            and not isinstance(exc, openai.APITimeoutError)
            and not text
            and self._client is not None
        ):
            self._retire_client(self._client)
            self._client = None
        if isinstance(exc, openai.APITimeoutError):
            result = self._timeout(exc, start, text=text, usage=usage)
            return result.model_copy(update={"error_kind": "timeout_inactivity"})
        if isinstance(exc, TimeoutError):
            result = self._timeout(
                RuntimeError("wall clock timeout"), start, text=text, usage=usage
            )
            return result.model_copy(update={"error_kind": "timeout_wall"})
        kind, hint = classify_transport_error(
            exc,
            status_code=getattr(exc, "status_code", None),
            body=_error_body(exc),
            text=text,
            output_tokens=usage.output_tokens if usage else 0,
        )
        if kind not in ("none", "other"):
            result = self._error(exc, start, text=text, usage=usage)
            return result.model_copy(update={"error_kind": kind, "transport_hint": hint})
        if isinstance(exc, openai.RateLimitError):
            return self._quota(exc, start, text=text, usage=usage)
        if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return self._auth(exc, start, text=text, usage=usage)
        result = self._error(exc, start, text=text, usage=usage)
        return result.model_copy(update={"error_kind": kind, "transport_hint": hint})

    def _request_kwargs(self, req: TurnRequest, with_stream_options: bool) -> dict[str, object]:
        self._client_for_loop()  # ensure the loop-live client exists before creating
        kwargs: dict[str, object] = {
            "model": self.spec.model,
            "messages": self._messages(req),
            "stream": True,
            "timeout": req.timeout_s,
        }
        if with_stream_options and self.spec.stream_usage:
            kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    async def _create_with_fallback(self, req: TurnRequest) -> object:
        """Create the stream; a 400 with stream_options gets ONE clean retry without."""
        client = self._client_for_loop()
        completions = client.chat.completions  # type: ignore[attr-defined]
        try:
            return await completions.create(**self._request_kwargs(req, True))  # type: ignore[attr-defined]
        except openai.BadRequestError as exc:
            if not self.spec.stream_usage or "stream_options" not in str(exc).lower():
                raise
            retry_kwargs = self._request_kwargs(req, False)
            return await completions.create(**retry_kwargs)  # type: ignore[attr-defined]

    def _messages(self, req: TurnRequest) -> list[dict[str, str]]:
        if req.messages:
            return [m.model_dump() for m in req.messages]
        return [{"role": "user", "content": req.prompt}]

    async def _consume(
        self,
        stream: object,
        on_event: OnEvent | None,
        start: float,
        req: TurnRequest,
        state: dict[str, Any] | None = None,
    ) -> TurnResult:
        texts: list[str] = state["texts"] if state is not None else []
        text_chars = 0
        input_tokens = output_tokens = 0
        cost_usd: float | None = None
        served: str | None = None
        cache_read = 0
        record_id: str | None = None
        finish_reason: str | None = None
        try:
            async for chunk in stream:  # type: ignore[union-attr]
                if served is None:
                    served = sanitize_served_model(getattr(chunk, "model", None))
                    if state is not None:
                        state["served"] = served
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    fr = getattr(choices[0], "finish_reason", None)
                    if fr:
                        finish_reason = str(fr).lower().replace("-", "_")
                    delta_obj = getattr(choices[0], "delta", None)
                    delta = getattr(delta_obj, "content", None) if delta_obj is not None else None
                    if delta and text_chars < MAX_API_TEXT_CHARS:
                        texts.append(delta)
                        text_chars += len(delta)
                        if on_event:
                            with contextlib.suppress(Exception):
                                on_event(Event(kind="text", text=self._public_redact(delta)))
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
                    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
                    cost_usd = _valid_cost(getattr(usage, "cost", None))
                    cache_read = _cached_tokens(usage)
                    rid = getattr(chunk, "id", None)
                    if rid:
                        record_id = str(rid)
                    if state is not None:
                        state["input_tokens"] = input_tokens
                        state["output_tokens"] = output_tokens
                        state["cost_usd"] = cost_usd
                        state["cache_read"] = cache_read
                        state["record_id"] = record_id
        except Exception as exc:  # noqa: BLE001 - classify with preserved text/usage (M-14)
            err_res = self._classify_exception(
                exc,
                start,
                text=self._public_redact("".join(texts)),
                usage=self._usage(input_tokens, output_tokens, cost_usd, cache_read, record_id),
            )
            had = True if (any(texts) or output_tokens > 0) else _exc_had_call(exc, err_res)
            return _stamp_served(err_res, served, had)
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    res = close()
                    if asyncio.iscoroutine(res):
                        await res
        text = self._public_redact("".join(texts))
        usage_obj = self._usage(input_tokens, output_tokens, cost_usd, cache_read, record_id)
        if finish_reason == "content_filter":
            return _stamp_served(
                TurnResult(
                    stop=Stop.ERROR,
                    text=text,
                    error="provider content_filter",
                    usage=usage_obj,
                    duration_s=_elapsed(start),
                ),
                served,
                True,
            )
        if not text:
            return _stamp_served(
                self._error(RuntimeError("empty stream: no content chunks"), start),
                served,
                True,
            )
        return _stamp_served(
            TurnResult(
                stop=Stop.DONE,
                text=text,
                usage=usage_obj,
                duration_s=_elapsed(start),
            ),
            served,
            True,
        )

    def _usage(
        self,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        cache_read_tokens: int = 0,
        provider_record_id: str | None = None,
    ) -> Usage:
        cost_usd = _valid_cost(cost_usd)
        if cost_usd is not None:
            cost_status = "reported"
        elif self.spec.input_cost_per_m is not None or self.spec.output_cost_per_m is not None:
            if cache_read_tokens > input_tokens:
                cost_usd, cost_status = None, "unknown"
            else:
                cost_usd = self._priced_cost(input_tokens - cache_read_tokens, output_tokens)
                cost_status = "estimated"
        else:
            cost_usd, cost_status = None, "unknown"
        return Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            cache_read_tokens=cache_read_tokens,
            cost_status=cost_status,
            provider_record_id=provider_record_id,
        )

    def _priced_cost(self, input_tokens: int, output_tokens: int) -> float:
        in_rate = self.spec.input_cost_per_m or 0.0
        out_rate = self.spec.output_cost_per_m or 0.0
        return input_tokens / 1e6 * in_rate + output_tokens / 1e6 * out_rate

    def _retire_client(self, client: object) -> None:
        """Close an evicted HTTP client promptly instead of retaining open pools."""
        close = getattr(client, "close", None)
        if close is None:
            return
        try:
            res = close()  # type: ignore[operator]
        except Exception:  # noqa: BLE001 - cleanup never masks a backend failure
            return
        if not inspect.isawaitable(res):
            return

        async def _drain() -> None:
            with contextlib.suppress(Exception):
                await res

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_drain())
            return
        tasks: set[asyncio.Task[None]] = self.__dict__.setdefault("_closing_tasks", set())
        task = loop.create_task(_drain())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def aclose(self) -> None:
        clients = (
            [self._client, *self._stale_clients] if self._client else list(self._stale_clients)
        )
        self._client = None
        self._stale_clients.clear()
        for client in clients:
            if client is not None and hasattr(client, "close"):
                with contextlib.suppress(Exception):
                    res = client.close()  # type: ignore[attr-defined]
                    if asyncio.iscoroutine(res):
                        await res
        pending = list(getattr(self, "_closing_tasks", ()))
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _quota(
        self, exc: Exception, start: float, text: str = "", usage: Usage | None = None
    ) -> TurnResult:
        headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
        retry_after = self._retry_after(headers) or parse_retry_after(str(exc), _utc_now())
        return TurnResult(
            stop=Stop.QUOTA,
            text=text,
            error=self._redact(str(exc)),
            usage=usage or Usage(),
            retry_after_s=retry_after,
            duration_s=_elapsed(start),
        )

    def _retry_after(self, headers: object) -> int | None:
        get = headers.get if hasattr(headers, "get") else (lambda _name: None)
        for name in ("retry-after", "x-ratelimit-reset-requests"):
            raw = get(name)
            if not raw:
                continue
            seconds = _duration_header_seconds(str(raw))
            if seconds is not None and math.isfinite(seconds):
                return min(max(1, math.ceil(seconds)), 30 * 86400)
        return None

    def _auth(
        self, exc: Exception, start: float, text: str = "", usage: Usage | None = None
    ) -> TurnResult:
        return TurnResult(
            stop=Stop.AUTH,
            text=text,
            error=self._redact(str(exc)),
            usage=usage or Usage(),
            duration_s=_elapsed(start),
        )

    def _timeout(
        self, exc: Exception, start: float, text: str = "", usage: Usage | None = None
    ) -> TurnResult:
        return TurnResult(
            stop=Stop.TIMEOUT,
            text=text,
            error=self._redact(str(exc)),
            usage=usage or Usage(),
            duration_s=_elapsed(start),
        )

    def _error(
        self, exc: Exception, start: float, text: str = "", usage: Usage | None = None
    ) -> TurnResult:
        return TurnResult(
            stop=Stop.ERROR,
            text=text,
            error=self._redact(str(exc)),
            usage=usage or Usage(),
            duration_s=_elapsed(start),
        )


def _error_body(exc: Exception) -> str:
    raw = getattr(exc, "body", None)
    if raw is not None and str(raw).strip():
        return str(raw)
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    with contextlib.suppress(Exception):
        text = getattr(response, "text", "")
        if isinstance(text, str):
            return text
    return ""


def _elapsed(start: float) -> float:
    return max(time.monotonic() - start, 1e-6)


def _utc_now():
    return datetime.now(UTC)

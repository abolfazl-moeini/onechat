"""Classify transport diagnostics without retaining their potentially sensitive contents."""

from __future__ import annotations

import re
import socket
import ssl
from typing import Literal

ErrorKind = Literal[
    "none",
    "pre_send_transient",
    "proxy_auth",
    "waf_html",
    "retryable_transport",
    "structural_local",
    "timeout_inactivity",
    "timeout_wall",
    "session_quota",
    "billing_credits",
    "context_overflow",
    "plugin_mcp_auth",
    "runner_local",
    "model_unavailable",
    "other",
]

_MODEL_UNAVAILABLE_RE = re.compile(
    r"\bprovider\.no-route\b"
    r"|\bmodel\s+unavailable\b"
    r"|\bno\s+endpoints\s+found\b"
    r"|\b(?:unknown|unsupported|invalid)\s+model\b"
    r"|\bmodel\b[^\n]{0,80}\b"
    r"(?:not\s+found|does\s+not\s+exist|no\s+longer\s+available|deprecated|unavailable)\b",
    re.I,
)

_STATUS = re.compile(
    r"(?:\bHTTP(?:/\d(?:\.\d)?)?\s+|\bstatus(?:[_\s-]*code)?[_:\s]*|"
    r"\berror code:\s*)(403|407|502|503|504)\b",
    re.I,
)
_LOCAL = ("cdp", "remote debugging", "not running")
_CONNECT = ("connection refused", "cannot connect", "connect error")


def extract_exception_chain(exc: BaseException) -> str:
    """Read a bounded exception chain, including chained socket and TLS errors."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < 8:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return "\n".join(parts)


def is_proxy_or_waf_html_error(status_code: int | None, body: str) -> bool:
    """Recognize HTML proxy challenges while leaving JSON authentication errors intact."""
    if status_code not in (403, 407, 502, 503, 504):
        return False
    stripped = body.lstrip()
    if not stripped or stripped.startswith(("{", "[")):
        return False
    lowered = stripped.lower()
    html = "<!doctype html" in lowered or re.search(r"<html[\s>]", lowered) is not None
    challenge = (
        any(
            marker in lowered
            for marker in ("just a moment", "cf-browser-verification", "challenge-platform")
        )
        and "<" in stripped
    )
    return html or challenge


def _inferred_status(chain: str, body: str) -> int | None:
    match = _STATUS.search(chain + "\n" + body)
    return int(match.group(1)) if match else None


def classify_transport_error(
    exc: BaseException,
    *,
    status_code: int | None = None,
    body: str = "",
    text: str = "",
    output_tokens: int = 0,
) -> tuple[ErrorKind, str | None]:
    """Return a stable category and a non-secret hint for a failed transport."""
    if status_code in (401, 429):
        return "other", None
    chain = extract_exception_chain(exc)
    lowered = chain.lower()
    observed = status_code if status_code is not None else _inferred_status(chain, body)
    if observed == 407 or (status_code is None and "proxy authentication required" in lowered):
        return "proxy_auth", "proxy_authentication"
    if is_proxy_or_waf_html_error(observed, body or chain):
        return "waf_html", "proxy_or_waf"
    if any(word in lowered for word in _CONNECT) and any(word in lowered for word in _LOCAL):
        return "structural_local", "local_connection"
    transport = _connection_hint(exc, lowered)
    if transport and not text and output_tokens == 0:
        return "pre_send_transient", transport
    if status_code == 404 and _MODEL_UNAVAILABLE_RE.search(body or chain):
        return "model_unavailable", "model_unavailable"
    if observed in (502, 503, 504) or "unexpected eof" in lowered:
        return "retryable_transport", "upstream_transport"
    return "other", None


def _connection_hint(exc: BaseException, lowered: str) -> str | None:
    if isinstance(exc, ssl.SSLCertVerificationError) or any(
        marker in lowered for marker in ("certificate verify failed", "sslcertverificationerror")
    ):
        return "tls_certificate"
    if isinstance(exc, socket.gaierror) or any(
        marker in lowered
        for marker in ("name or service not known", "name resolution", "getaddrinfo", "gaierror")
    ):
        return "dns"
    if "connection refused" in lowered:
        return "connection_refused"
    return None


def classify_cli_failure_text(text: str) -> ErrorKind | None:
    """Adapted from sideboard (Apache-2.0). Classify CLI failure messages in order."""
    s = text.lower()
    plugin = any(word in s for word in ("mcp", "posthog", "rmcp", "connector", "plugin"))
    auth_req = any(word in s for word in ("authrequired", "authorization required"))
    near_mcp_unauth = bool(
        re.search(
            r"\b(?:mcp|posthog|rmcp|connector)\b.{0,80}\b(?:unauthorized|401)\b|"
            r"\b(?:unauthorized|401)\b.{0,80}\b(?:mcp|posthog|rmcp|connector)\b",
            s,
            re.DOTALL,
        )
    )
    if (
        (plugin and auth_req)
        or near_mcp_unauth
        or ("rmcp" in s and any(w in s for w in ("fatal", "transport", "died")))
        or "invalid transport in mcp_servers" in s
    ):
        return "plugin_mcp_auth"
    if re.search(r"prompt is too long|context.*(?:too long|exceed)|conversation too long", s):
        return "context_overflow"
    if re.search(
        r"credit balance is too low|out of credits|insufficient.?quota|"
        r"billing(?:_error| error| limit| issue| hard limit| suspended|"
        r" inactive| disabled| required| past due| account| quota| cap)",
        s,
    ):
        return "billing_credits"
    if re.search(
        r"you've hit your|hit your (?:session|weekly|opus) limit|usage limit|resource_exhausted", s
    ):
        return "session_quota"
    if re.search(r"rate.?limit|too many requests|\b429\b", s) and "reset" in s:
        return "session_quota"
    if re.search(r"runner local|executable not found|spawn .*enoent", s):
        return "runner_local"
    if _MODEL_UNAVAILABLE_RE.search(s):
        return "model_unavailable"
    return None

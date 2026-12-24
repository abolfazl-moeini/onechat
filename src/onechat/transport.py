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
    "other",
]

_STATUS = re.compile(
    r"(?:\bHTTP(?:/\d(?:\.\d)?)?\s+|\bstatus(?:[_\s-]*code)?[_:\s]*|"
    r"\berror code:\s*)(403|407|502|503|504)\b",
    re.I,
)
_LOCAL = ("127.0.0.1", "localhost", "cdp", "remote debugging", "not running")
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
    lowered = body.lower()
    html = any(marker in lowered for marker in ("<!doctype html", "<html", "<head", "<body"))
    cloudflare = any(
        marker in lowered for marker in ("cloudflare", "just a moment", "attention required")
    )
    return html or cloudflare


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
    statuses = {int(match) for match in _STATUS.findall(chain + "\n" + body)}
    if status_code is not None:
        statuses.add(status_code)
    if 407 in statuses or "proxy authentication required" in lowered:
        return "proxy_auth", "proxy_authentication"
    match = _STATUS.search(chain + "\n" + body)
    observed_status = (
        status_code if status_code is not None else int(match.group(1)) if match else None
    )
    if is_proxy_or_waf_html_error(observed_status, body or chain):
        return "waf_html", "proxy_or_waf"
    if any(word in lowered for word in _CONNECT) and any(word in lowered for word in _LOCAL):
        return "structural_local", "local_connection"
    transport = _connection_hint(exc, lowered)
    if transport and not text and output_tokens == 0:
        return "pre_send_transient", transport
    if statuses & {502, 503, 504} or "unexpected eof" in lowered:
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

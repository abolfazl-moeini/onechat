"""Secret redaction (Plan 02 §9 / T04): mask known provider token shapes and configured
env var values. Boundary-anchored patterns: snake_case identifiers that merely start
with sk/ask never match; real provider prefixes, Bearer headers and URL userinfos do."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from typing import Any

PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)

SECRET_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"  # openai / anthropic style
    r"|gsk_[A-Za-z0-9]{16,}"  # groq
    r"|AIza[0-9A-Za-z_-]{35}"  # google api key
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"  # github classic
    r"|github_pat_[A-Za-z0-9_]{20,}"  # github fine-grained
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"  # slack
    r"|nvapi-[A-Za-z0-9_-]{16,}"  # nvidia nim
    r"|ya29\.[A-Za-z0-9._-]{20,}"  # google oauth access token
    r"|csk-[A-Za-z0-9_-]{16,}"  # cerebras style
    r"|hf_[A-Za-z0-9]{16,}"  # huggingface
    r"|AKIA[0-9A-Z]{16}"  # aws access key id
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"  # JWT
    r")"
)
BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
URL_USERINFO_RE = re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")
MASK = "[REDACTED]"

_MIN_ENV_VALUE_LEN = 8


def redact(text: str) -> str:
    """Mask secret-shaped tokens (T04: provider-prefix exact shapes, no sk/ask false hits)."""
    out = SECRET_RE.sub(MASK, PEM_RE.sub(MASK, text))
    out = BEARER_RE.sub("Bearer " + MASK, out)
    return URL_USERINFO_RE.sub(MASK, out)


def make_redactor(
    api_key_envs: list[str], extra_values: Iterable[str] = ()
) -> Callable[[str], str]:
    """Build a redactor that also masks the *values* of the named env vars (if set)
    and any inline literal secret values. Values shorter than 8 chars are skipped."""
    literals = [v for v in extra_values if len(v) >= _MIN_ENV_VALUE_LEN]

    def _redact(text: str) -> str:
        out = redact(text)
        for name in api_key_envs:
            value = os.environ.get(name, "")
            if len(value) >= _MIN_ENV_VALUE_LEN:
                out = out.replace(value, MASK)
        for value in literals:
            out = out.replace(value, MASK)
        return out

    return _redact


_DIAGNOSTIC_KEYS = (
    r"proxy-authorization|authorization|set-cookie|cookie|x-api-key|x-auth-token|"
    r"access_token|accessToken|refresh_token|refreshToken|id_token|idToken|"
    r"password|passwd|client_secret|clientSecret|api_key|apiKey|apikey|secret|token"
)
_QUOTED_VALUE = re.compile(
    rf"""(?<![A-Za-z0-9_-])((?:"(?:{_DIAGNOSTIC_KEYS})"|'(?:{_DIAGNOSTIC_KEYS})'|"""
    rf"""(?:{_DIAGNOSTIC_KEYS}))\s*[:=]\s*)"""
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""",
    re.IGNORECASE,
)
_COOKIE_HEADER = re.compile(
    r"""(?<![A-Za-z0-9_"-])((?:set-)?cookie\s*:\s*)(?!["'])([^\r\n]+)""",
    re.IGNORECASE,
)
_COOKIE_FLAG_ATTRS = frozenset({"httponly", "secure", "partitioned"})
_DIAG_STATUS_RE = re.compile(r"^status=\d{3}$", re.IGNORECASE)
_HEADER_VALUE = re.compile(
    r"""(?<![A-Za-z0-9_"-])((?:proxy-authorization|authorization|set-cookie|cookie|"""
    r"""x-api-key|x-auth-token)\s*:\s*)(?!["'])([^\r\n;,]+?)(?=\s+[\w-]+=|[\r\n;,]|$)""",
    re.IGNORECASE,
)
_BARE_VALUE = re.compile(
    rf"""(?<![A-Za-z0-9_-])((?:{_DIAGNOSTIC_KEYS})\s*[:=]\s*)"""
    r"""(?!\[REDACTED\])([^\s&;,"'\]}]+)""",
    re.IGNORECASE,
)
_EMAIL = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9_.-]|:[^\s]*/)",
)
_HOME = re.compile(r"""((?:/Users/|/home/|[A-Za-z]:\\Users\\))([^/\\\s"']+)""", re.I)


def _mask_quoted(match: re.Match[str]) -> str:
    value = match.group(2)
    key = match.group(1).rstrip(":= \t").strip("\"'").lower()
    headers = {
        "proxy-authorization",
        "authorization",
        "set-cookie",
        "cookie",
        "x-api-key",
        "x-auth-token",
    }
    inner = value[1:-1]
    if key not in headers and (len(inner) < 4 or inner.lower() in {"true", "false", "null"}):
        return match.group(0)
    return match.group(1) + value[0] + MASK + value[0]


def _mask_bare(match: re.Match[str]) -> str:
    value = match.group(2)
    if len(value) < 4 or value.lower() in {"true", "false", "null"} or value == MASK:
        return match.group(0)
    return match.group(1) + MASK


def _mask_cookie_header(match: re.Match[str]) -> str:
    prefix, raw = match.group(1), match.group(2)
    is_set_cookie = prefix.lower().startswith("set-cookie")
    out_parts: list[str] = []
    for idx, part in enumerate(raw.split(";")):
        stripped = part.strip()
        lead = part[: len(part) - len(part.lstrip())]
        key = stripped.split("=", 1)[0].strip().lower()
        keep = (
            not stripped
            or stripped == MASK
            or _DIAG_STATUS_RE.match(stripped) is not None
            or (is_set_cookie and idx > 0 and "=" not in stripped and key in _COOKIE_FLAG_ATTRS)
        )
        out_parts.append(part if keep else f"{lead}{MASK}")
    return prefix + ";".join(out_parts)


def redact_secrets(text: str) -> str:
    """Mask secret tokens, sensitive KV values, and secret headers without stripping paths/PII."""
    out = redact(text)
    out = _QUOTED_VALUE.sub(_mask_quoted, out)
    out = _COOKIE_HEADER.sub(_mask_cookie_header, out)
    out = _HEADER_VALUE.sub(lambda m: m.group(1) + MASK, out)
    return _BARE_VALUE.sub(_mask_bare, out)


def make_secret_redactor(
    api_key_envs: list[str], extra_values: Iterable[str] = ()
) -> Callable[[str], str]:
    """Build a secret-only redactor for tool events and persisted transcript text."""
    configured = make_redactor(api_key_envs, extra_values)

    def clean(text: str) -> str:
        return redact_secrets(configured(text))

    return clean


def redact_diagnostic(text: str) -> str:
    """Mask additional secrets in diagnostic messages without changing public text."""
    out = redact_secrets(text)
    out = _EMAIL.sub(MASK, out)
    return _HOME.sub(lambda m: m.group(1) + MASK, out)


def make_diagnostic_redactor(
    api_key_envs: list[str], extra_values: Iterable[str] = ()
) -> Callable[[str], str]:
    """Build a diagnostic redactor with configured secret values."""
    configured = make_redactor(api_key_envs, extra_values)

    def clean(text: str) -> str:
        return redact_diagnostic(configured(text))

    return clean


def redact_tree(value: Any, redactor: Callable[[str], str] = redact) -> Any:
    if isinstance(value, str):
        return redactor(value)
    if isinstance(value, dict):
        return {key: redact_tree(item, redactor) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_tree(item, redactor) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_tree(item, redactor) for item in value)
    return value


def redact_json(value: Any, redactor: Callable[[str], str] = redact) -> str:
    return redactor(json.dumps(redact_tree(value, redactor), ensure_ascii=False))

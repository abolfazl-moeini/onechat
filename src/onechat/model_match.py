"""Adapted from harnessrouter (Apache-2.0) and alook (Apache-2.0)."""

from __future__ import annotations

import re
from typing import Literal

_VERSION_SUFFIX_RE = re.compile(r"^(?:-(\d{2,}|v\d+|preview|latest))+$", re.I)
_PLACEHOLDERS = frozenset({"unknown", "none", "null", "n/a", "default"})


def sanitize_served_model(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if (
        not text
        or len(text) > 256
        or text.lower() in _PLACEHOLDERS
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)
    ):
        return None
    return text


def served_model_reason(
    served: str | None, *, had_model_call: bool | None
) -> Literal["no_model_call", "not_reported", "unconfirmed"] | None:
    if served is not None:
        return None
    if had_model_call is False:
        return "no_model_call"
    if had_model_call is True:
        return "not_reported"
    return "unconfirmed"


def is_same_model(requested: str, served: str, aliases: dict[str, set[str]] | None = None) -> bool:
    a = requested.strip().lower().split("/")[-1].replace(".", "-")
    s = served.strip().lower().split("/")[-1].replace(".", "-")
    if not a or not s:
        return False
    if a == s:
        return True
    if aliases is not None and served.strip().lower() in aliases.get(
        requested.strip().lower(), set()
    ):
        return True
    return s.startswith(a) and _VERSION_SUFFIX_RE.match(s[len(a) :]) is not None

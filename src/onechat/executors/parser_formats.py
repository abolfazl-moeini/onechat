"""Shared parser plumbing (T06): Parsed model, tolerant JSON/typing helpers, registry.

Handler classes live next to their stream families: ``parser_cc.py`` (claude-code-like),
``parser_tool_streams.py`` (codex / agy / opencode). Wrong-typed nested fields are a
no-op, never a crash (garbage lines are ignored, Plan 02 §5).
"""

from __future__ import annotations

import json
import math
from typing import Any

from pydantic import BaseModel, Field

from ..contracts import Event, Usage
from ..redact import redact

__all__ = [
    "Parsed",
    "_safe_json",
    "_safe_int",
    "_safe_cost",
    "_dict_or",
    "_tool_target",
    "_cc_usage",
    "redact",
]


class Parsed(BaseModel):
    text: str = ""
    session_id: str | None = None
    usage: Usage = Field(default_factory=Usage)
    error: str | None = None
    model: str | None = None
    quota_reset_at: float | None = None
    events: list[Event] = Field(default_factory=list)


def _safe_json(line: str) -> dict | None:
    stripped = line.strip()
    if not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _dict_or(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _safe_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not math.isfinite(number):
            return 0
        return max(int(number), 0)
    if isinstance(value, str):
        try:
            return max(int(float(value)), 0)
        except (ValueError, OverflowError):
            return 0
    return 0


def _safe_cost(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) and number >= 0 else None
    return None


def _tool_target(tool_input: object) -> str:
    """First recognizable target field of a tool_use input (Plan 02 §5 example)."""
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "path", "notebook", "url", "command", "pattern"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return f" {redact(value)}"
    return ""


def _model_cost(data: dict) -> float | None:
    models = _dict_or(data.get("modelUsage")) or _dict_or(data.get("model_usage"))
    costs = []
    for model in models.values():
        if isinstance(model, dict):
            raw = model.get("costUSD")
            cost = _safe_cost(model.get("cost_usd") if raw is None else raw)
            if cost is not None:
                costs.append(cost)
    return _safe_cost(sum(costs)) if costs else _safe_cost(data.get("cost_usd"))


def _cc_usage(data: dict) -> Usage:
    """Adapted from sideboard (Apache-2.0). Keep session snapshots separate from turn cost."""
    usage = _dict_or(data.get("usage"))
    read = _safe_int(usage.get("cache_read_input_tokens"))
    write = _safe_int(usage.get("cache_creation_input_tokens"))
    return Usage(
        input_tokens=_safe_int(usage.get("input_tokens")) + read + write,
        output_tokens=_safe_int(usage.get("output_tokens")),
        cache_read_tokens=read,
        cache_write_tokens=write,
        cost_usd=_model_cost(data),
        session_cost_usd=_safe_cost(data.get("total_cost_usd")),
    )

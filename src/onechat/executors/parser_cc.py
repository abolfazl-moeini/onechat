"""claude-code-like stream family (T06): claude, qwen, gemini + gemini-native extras.

Shapes: type=assistant (content blocks) / type=result (final text+usage) as captured in
tests/fixtures/cli/; gemini-native type=message / type=stats handled too (no live fixture
yet — compat.md §1 marks gemini turn-level shapes unverified).
"""

from __future__ import annotations

import math
import re

from ..contracts import Event, Usage
from ..model_match import sanitize_served_model
from .parser_formats import Parsed, _cc_usage, _dict_or, _safe_int, _safe_json, _tool_target


def _error_text(data: dict) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or "gemini error")
    return str(err or data.get("message") or data.get("content") or "gemini error")


_SHORT_FAILURE = re.compile(
    r"you've hit your|hit your (?:session|weekly|opus) limit|failed to authenticate|"
    r"credit balance is too low|out of credits|prompt is too long|"
    r"rate limit exceeded|invalid transport in mcp_servers",
    re.I,
)


def _short_failure(text: str) -> bool:
    return bool(text and len(text) <= 300 and "\n" not in text and _SHORT_FAILURE.search(text))


def _reset_timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        stamp = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(stamp) or stamp < 0:
        return None
    return stamp / 1000 if stamp > 1e11 else stamp


class CCFamily:
    """claude-code-like result family: claude, qwen, gemini (+ gemini-native extras)."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.events: list[Event] = []
        self.session_id: str | None = None
        self.usage = Usage()
        self.error: str | None = None
        self.model: str | None = None
        self.quota_reset_at: float | None = None

    def feed(self, line: str) -> list[Event]:
        data = _safe_json(line)
        if data is None:
            return []
        before = len(self.events)
        self._dispatch(data)
        return self.events[before:]

    def _dispatch(self, data: dict) -> None:
        if data.get("parent_tool_use_id"):
            return
        kind = data.get("type")
        session = data.get("session_id")
        parent_init = kind != "system" or data.get("subtype") == "init"
        if session and self.session_id is None and parent_init:
            self.session_id = str(session)
        if kind == "system" and data.get("subtype") == "init":
            m = sanitize_served_model(data.get("model"))
            if m:
                self.model = m
        if kind == "assistant":
            self._assistant(data)
        elif kind == "rate_limit_event":
            info = _dict_or(data.get("rate_limit_info"))
            if str(info.get("status") or "").lower() == "rejected":
                reset = _reset_timestamp(info.get("resetsAt") or info.get("resets_at"))
                if reset is not None:
                    self.quota_reset_at = reset
        elif kind == "result":
            self._result(data)
        elif kind == "message":  # gemini-native stream shape
            self._message(data)
        elif kind == "stats":  # gemini-native usage shape
            self._stats(data)
        elif kind == "error":
            self.error = _error_text(data)

    def _add_text(self, text: str) -> None:
        self.texts.append(text)
        self.events.append(Event(kind="text", text=text))

    def _assistant(self, data: dict) -> None:
        content = _dict_or(data.get("message")).get("content")
        if isinstance(content, str):
            self._add_text(content)
            return
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                self._add_text(str(block["text"]))
            elif block.get("type") == "tool_use":
                summary = f"tool: {block.get('name', 'unknown')}{_tool_target(block.get('input'))}"
                self.events.append(Event(kind="tool", text=summary))

    def _message(self, data: dict) -> None:
        if data.get("role") == "user":
            return
        if str(data.get("status") or "").lower() in ("error", "failed") or data.get("error"):
            self.error = _error_text(data)
            return
        content = (
            data.get("content")
            if "content" in data
            else _dict_or(data.get("message")).get("content")
        )
        if isinstance(content, str):
            self._add_text(content)
            return
        for part in content if isinstance(content, list) else []:
            text = part.get("text") if isinstance(part, dict) else part
            if isinstance(text, str) and text:
                self._add_text(text)

    def _stats(self, data: dict) -> None:
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else data
        self.usage = Usage(
            input_tokens=_safe_int(usage.get("input_tokens")),
            output_tokens=_safe_int(usage.get("output_tokens")),
        )

    def _result(self, data: dict) -> None:
        stats = data.get("stats")
        if isinstance(stats, dict):
            self._stats(stats)
        elif any(
            k in data for k in ("usage", "modelUsage", "model_usage", "cost_usd", "total_cost_usd")
        ):
            self.usage = _cc_usage(data)
        result_text = str(data.get("result") or "")
        if (
            data.get("is_error")
            or str(data.get("subtype") or "").lower().startswith("error")
            or str(data.get("status") or "").lower() in ("error", "failed")
            or bool(data.get("error"))
            or _short_failure(result_text)
        ):
            self._result_error(data)
            return
        if not result_text:
            return
        joined = "\n".join(t for t in self.texts if t)
        if not self.texts or (result_text != self.texts[-1] and result_text != joined):
            self._add_text(result_text)

    def _result_error(self, data: dict) -> None:
        err = data.get("error")
        errors = data.get("errors")
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
        elif err:
            msg = str(err)
        elif data.get("result"):
            msg = str(data["result"])
        elif isinstance(errors, list) and errors:
            msg = "; ".join(str(e) for e in errors)
        else:
            msg = self.texts[-1] if self.texts else "error"
        self.error = msg
        self.texts.clear()

    def finalize(self) -> Parsed:
        out = Parsed(
            text="\n".join(t for t in self.texts if t),
            session_id=self.session_id,
            usage=self.usage,
            error=self.error,
            model=self.model,
            quota_reset_at=self.quota_reset_at,
            events=self.events,
        )
        if out.text == "" and out.error is None and not any(e.kind == "tool" for e in out.events):
            out.error = "no assistant text in stream"
        return out

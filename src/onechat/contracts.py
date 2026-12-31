"""Router contracts (Plan 02 §2): executor specs, turn request/result, executor protocol."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from datetime import datetime
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .transport import ErrorKind

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_INSECURE_TRUE = {"1", "true", "yes", "on"}
WEB_APP_PROFILE_MODES: dict[str, tuple[str, ...]] = {
    "grok_web": ("default", "deepsearch", "think"),
    "chatgpt_web": ("default", "search", "deep_research"),
    "perplexity_web": ("default", "pro"),
    "deepseek_web": ("default", "search", "deepthink", "deepthink_search"),
}


class Tier(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    MAX = 4


class CostClass(StrEnum):
    FREE = "free"
    SUBSCRIPTION = "subscription"
    PAID = "paid"


class Capability(StrEnum):
    CHAT = "chat"
    CODE = "code"  # edits files / runs commands in workdir


class Stop(StrEnum):
    DONE = "done"
    QUOTA = "quota"
    AUTH = "auth"
    ERROR = "error"
    TIMEOUT = "timeout"


_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")


def _parse_hhmm(value: str, *, allow_24: bool = False) -> int:
    m = _HHMM_RE.match(value.strip())
    if not m:
        raise ValueError(f"invalid time {value!r}; expected HH:MM")
    hour, minute = int(m.group(1)), int(m.group(2))
    if allow_24 and hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time {value!r}; hour/minute out of range")
    return hour * 60 + minute


class TimeWindow(BaseModel):
    """Half-open [start, end) daily time window evaluated in a fixed IANA timezone."""

    model_config = ConfigDict(extra="forbid")

    start: str
    end: str
    tz: str = "UTC"

    @model_validator(mode="after")
    def _validate(self) -> TimeWindow:
        s_min = _parse_hhmm(self.start)
        e_min = _parse_hhmm(self.end, allow_24=True)
        if s_min == e_min:
            raise ValueError("TimeWindow start and end must differ")
        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, KeyError) as exc:
            raise ValueError(f"unknown timezone {self.tz!r}") from exc
        return self

    def contains(self, now_ts: float) -> bool:
        """Return True if now_ts (Unix epoch seconds) falls inside [start, end) in self.tz."""
        dt = datetime.fromtimestamp(now_ts, tz=ZoneInfo(self.tz))
        minute = dt.hour * 60 + dt.minute
        s_min = _parse_hhmm(self.start)
        e_min = _parse_hhmm(self.end, allow_24=True)
        if s_min < e_min:
            return s_min <= minute < e_min
        return minute >= s_min or minute < e_min


class Limits(BaseModel):
    rpm: int | None = Field(default=None, gt=0)
    rpd: int | None = Field(default=None, gt=0)


class ExecutorSpec(BaseModel):
    """One backend instance. Validators enforce cli/api shape differences."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str
    kind: Literal["cli", "api", "gemini_desktop", "web_app"]
    profile: str | None = None
    model: str
    model_key: str | None = None
    scores: dict[str, float] = Field(default_factory=dict)
    only_skills: frozenset[str] = Field(default_factory=frozenset)
    exclude_skills: frozenset[str] = Field(default_factory=frozenset)
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    tier: Tier
    capabilities: frozenset[Capability] = Field(default_factory=frozenset)
    cost: CostClass
    family: str
    env: dict[str, str] = Field(default_factory=dict)
    inherit_env: bool = False
    base_url: str | None = None
    api_key_env: str | None = None
    desktop_state_dir: str | None = None
    web_mode: str | None = None
    web_state_dir: str | None = None
    limits: Limits = Field(default_factory=Limits)
    priority: int = 100
    enabled: bool = True
    active_windows: list[TimeWindow] = Field(default_factory=list)
    inactive_windows: list[TimeWindow] = Field(default_factory=list)
    input_cost_per_m: float | None = Field(default=None, ge=0)  # USD per 1M input tokens
    output_cost_per_m: float | None = Field(default=None, ge=0)  # USD per 1M output tokens
    stream_usage: bool = True  # send stream_options={"include_usage": True} (T08/D14)

    def is_active_at(self, now_ts: float) -> bool:
        """Return True if now_ts satisfies active_windows and inactive_windows."""
        active_ok = not self.active_windows or any(w.contains(now_ts) for w in self.active_windows)
        inactive_hit = bool(self.inactive_windows) and any(
            w.contains(now_ts) for w in self.inactive_windows
        )
        return active_ok and not inactive_hit

    @field_validator("only_skills", "exclude_skills", mode="before")
    @classmethod
    def _coerce_skill_set(cls, v: object) -> frozenset[str]:
        if v is None:
            raise ValueError("only_skills/exclude_skills must not be null")
        if isinstance(v, (list, tuple, set, frozenset)):
            items = [str(x).strip().lower() for x in v if str(x).strip()]
            if v and not items:
                # H-09: a non-empty gate that normalizes to nothing would fail open.
                raise ValueError("only_skills/exclude_skills must not be blank")
            return frozenset(items)
        if isinstance(v, str):
            items = [item.strip().lower() for item in v.split(",") if item.strip()]
            if not items:
                raise ValueError("only_skills/exclude_skills must not be blank")
            return frozenset(items)
        raise ValueError("only_skills/exclude_skills must be a list or comma-separated string")

    @model_validator(mode="after")
    def _validate_shape(self) -> ExecutorSpec:
        if self.kind != "web_app" and (self.web_mode is not None or self.web_state_dir is not None):
            raise ValueError("web_mode and web_state_dir require a web_app executor")
        if (
            self.web_state_dir is not None
            and not Path(self.web_state_dir).expanduser().is_absolute()
        ):
            raise ValueError("web_state_dir must be an absolute path")
        if self.kind == "web_app":
            if self.profile not in WEB_APP_PROFILE_MODES:
                raise ValueError("web_app executor requires a supported profile")
            if self.capabilities != frozenset({Capability.CHAT}):
                raise ValueError("web_app executor capabilities must be exactly {CHAT}")
            if any(
                value is not None
                for value in (
                    self.base_url,
                    self.api_key_env,
                    self.reasoning_effort,
                    self.desktop_state_dir,
                )
            ):
                raise ValueError("web_app executor must not set API or desktop fields")
            if (
                self.web_mode is not None
                and self.web_mode not in WEB_APP_PROFILE_MODES[self.profile]
            ):
                raise ValueError("web_mode is not supported by this web_app profile")
        if self.kind == "cli" and not self.profile:
            raise ValueError("cli executor requires a profile")
        if self.kind == "cli" and not self.capabilities:
            raise ValueError("cli executor requires at least one capability")
        if self.desktop_state_dir is not None and (
            self.kind != "gemini_desktop"
            or not Path(self.desktop_state_dir).expanduser().is_absolute()
        ):
            raise ValueError("desktop_state_dir requires a desktop executor and absolute path")
        if self.kind == "gemini_desktop":
            if not self.capabilities:
                raise ValueError("gemini_desktop executor requires at least one capability")
            if any(v is not None for v in (self.profile, self.base_url, self.api_key_env)):
                raise ValueError(
                    "gemini_desktop executor must not set profile, base_url, or api_key_env"
                )
            if self.reasoning_effort is not None:
                raise ValueError("gemini_desktop executor does not support reasoning_effort")
        if self.kind == "api":
            if not self.base_url or not self.api_key_env:
                raise ValueError("api executor requires base_url and api_key_env")
            if self.capabilities != frozenset({Capability.CHAT}):
                raise ValueError("api executor capabilities must be exactly {CHAT}")
            if self.reasoning_effort is not None:
                raise ValueError("api executor does not support reasoning_effort")
            parsed = urlparse(self.base_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError("api executor base_url must be an http(s) URL")
            allow_insecure = os.environ.get("ONECHAT_ALLOW_INSECURE_HTTP", "").lower() in (
                _INSECURE_TRUE
            )
            if (
                parsed.scheme == "http"
                and parsed.hostname not in _LOOPBACK_HOSTS
                and not allow_insecure
            ):
                raise ValueError(
                    "non-loopback http base_url is insecure; use https or set "
                    "ONECHAT_ALLOW_INSECURE_HTTP=1"
                )
        return self


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class Usage(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    session_cost_usd: float | None = Field(default=None, ge=0)
    cost_status: Literal["reported", "estimated", "unknown"] | None = None
    provider_record_id: str | None = None


class SpendSummary(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    total_usd: float = Field(default=0.0, ge=0)
    unpriced_calls: int = Field(default=0, ge=0)
    unpriced_input_tokens: int = Field(default=0, ge=0)
    unpriced_output_tokens: int = Field(default=0, ge=0)


class Event(BaseModel):
    kind: Literal["text", "tool", "status"]
    text: str


class TurnRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    prompt: str
    workdir: Path
    native_session_id: str | None = None
    messages: list[Message] | None = None
    timeout_s: int = Field(default=1800, gt=0)
    inactivity_timeout_s: int | None = Field(default=None, ge=0)
    isolate_plugins: bool = False


class TurnResult(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    stop: Stop
    text: str = ""
    native_session_id: str | None = None
    usage: Usage = Field(default_factory=Usage)
    retry_after_s: int | None = Field(default=None, ge=0)
    error: str | None = None
    error_kind: ErrorKind | None = None
    transport_hint: str | None = None
    duration_s: float = Field(default=0.0, ge=0)
    served_model: str | None = None
    served_model_reason: Literal["no_model_call", "not_reported", "unconfirmed"] | None = None
    truncated: bool = False


OnEvent = Callable[[Event], None]


class Executor(Protocol):
    spec: ExecutorSpec

    def available(self) -> bool: ...

    async def run(self, req: TurnRequest, on_event: OnEvent | None = None) -> TurnResult: ...


class Reply(BaseModel):
    text: str
    executor_id: str
    stop: Stop
    switched_from: list[str]
    turn_idx: int
    session_id: str = ""
    native_session_id: str | None = None
    continuity_mode: Literal["fresh", "native_resume", "handoff"] = "fresh"
    served_model: str | None = None
    served_model_reason: Literal["no_model_call", "not_reported", "unconfirmed"] | None = None
    family: str = ""
    truncated: bool = False


class NoExecutorAvailable(Exception):
    def __init__(self, retry_at: float | None = None) -> None:
        self.retry_at = retry_at
        super().__init__("no executor available")


class SessionBusy(Exception):
    pass

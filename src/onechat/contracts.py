"""Router contracts (Plan 02 §2): executor specs, turn request/result, executor protocol."""

from __future__ import annotations

import os
from collections.abc import Callable
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_INSECURE_TRUE = {"1", "true", "yes", "on"}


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


class Limits(BaseModel):
    rpm: int | None = Field(default=None, gt=0)
    rpd: int | None = Field(default=None, gt=0)


class ExecutorSpec(BaseModel):
    """One backend instance. Validators enforce cli/api shape differences."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str
    kind: Literal["cli", "api"]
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
    limits: Limits = Field(default_factory=Limits)
    priority: int = 100
    enabled: bool = True
    input_cost_per_m: float | None = Field(default=None, ge=0)  # USD per 1M input tokens
    output_cost_per_m: float | None = Field(default=None, ge=0)  # USD per 1M output tokens
    stream_usage: bool = True  # send stream_options={"include_usage": True} (T08/D14)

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
        if self.kind == "cli" and not self.profile:
            raise ValueError("cli executor requires a profile")
        if self.kind == "cli" and not self.capabilities:
            raise ValueError("cli executor requires at least one capability")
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


class TurnResult(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    stop: Stop
    text: str = ""
    native_session_id: str | None = None
    usage: Usage = Field(default_factory=Usage)
    retry_after_s: int | None = Field(default=None, ge=0)
    error: str | None = None
    duration_s: float = Field(default=0.0, ge=0)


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


class NoExecutorAvailable(Exception):
    def __init__(self, retry_at: float | None = None) -> None:
        self.retry_at = retry_at
        super().__init__("no executor available")


class SessionBusy(Exception):
    pass

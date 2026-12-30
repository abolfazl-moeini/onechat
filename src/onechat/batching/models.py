"""Batch API state machine, canonical IR, normalized usage, and result models."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Provider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"


class JobState(StrEnum):
    DRAFT = "draft"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    SUBMITTING = "submitting"
    SUBMISSION_UNKNOWN = "submission_unknown"
    SUBMITTED = "submitted"
    POLLING = "polling"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    PARTIAL_FAILED = "partial_failed"
    EXPIRED = "expired"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PARSED = "parsed"
    RESUMED = "resumed"


VALID_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.DRAFT: frozenset({JobState.UPLOADING, JobState.SUBMITTING, JobState.CANCELLED}),
    JobState.UPLOADING: frozenset(
        {JobState.UPLOADED, JobState.UPLOADING, JobState.FAILED, JobState.CANCELLED}
    ),
    JobState.UPLOADED: frozenset({JobState.SUBMITTING, JobState.CANCELLED}),
    JobState.SUBMITTING: frozenset(
        {
            JobState.SUBMITTED,
            JobState.SUBMISSION_UNKNOWN,
            JobState.FAILED,
            JobState.CANCELLED,
        }
    ),
    # A reconcile miss proves the write-ahead POST never landed, so the job may retry the
    # upload/submit from UPLOADED (operator cancel stays available).
    JobState.SUBMISSION_UNKNOWN: frozenset(
        {JobState.POLLING, JobState.UPLOADED, JobState.FAILED, JobState.CANCELLED}
    ),
    JobState.SUBMITTED: frozenset({JobState.POLLING, JobState.CANCELLED}),
    JobState.POLLING: frozenset(
        {
            JobState.POLLING,
            JobState.DOWNLOADING,
            JobState.EXPIRED,
            JobState.FAILED,
            JobState.CANCELLED,
        }
    ),
    JobState.DOWNLOADING: frozenset(
        {
            JobState.DOWNLOADING,
            JobState.COMPLETED,
            JobState.PARTIAL_FAILED,
            JobState.EXPIRED,
            JobState.FAILED,
            JobState.CANCELLED,
        }
    ),
    JobState.COMPLETED: frozenset({JobState.PARSED}),
    JobState.PARTIAL_FAILED: frozenset({JobState.PARSED}),
    JobState.EXPIRED: frozenset({JobState.PARSED, JobState.RESUMED}),
    JobState.PARSED: frozenset({JobState.RESUMED}),
    JobState.FAILED: frozenset({JobState.PARSED, JobState.RESUMED}),
    JobState.CANCELLED: frozenset(),
    JobState.RESUMED: frozenset(),
}


class ItemState(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    SUCCEEDED = "succeeded"
    FAILED_RETRYABLE = "failed_retryable"
    RETRYABLE_MOD = "retryable_after_modification"
    FAILED_TERMINAL = "failed_terminal"
    EXPIRED = "expired"


class BatchLeaseLost(Exception):
    """Raised when a worker attempts to mutate a batch job it no longer owns."""


class BatchItem(BaseModel):
    """Canonical batch item IR mapped to provider-native JSONL by adapters."""

    model_config = ConfigDict(extra="forbid")

    caller_custom_id: str
    item_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    messages: list[dict[str, Any]]
    system: str | None = None
    max_tokens: int = Field(default=1024, ge=1)
    temperature: float | None = None
    json_schema: dict[str, Any] | None = None
    extra_params: dict[str, Any] = Field(default_factory=dict)


class BatchJob(BaseModel):
    """Snapshot of a persisted batch job row."""

    batch_id: str
    intent_id: str
    group_id: str | None = None
    parent_batch_id: str | None = None
    attempt: int = 1
    retry_budget: int = 2
    provider: Provider
    model: str
    endpoint: str = "/v1/chat/completions"
    state: JobState = JobState.DRAFT
    remote_file_id: str | None = None
    remote_batch_id: str | None = None
    max_cost_usd: float | None = None
    total_cost_usd: float = 0.0
    run_id: str | None = None


class NormalizedUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    input_includes_cached: bool = True
    service_tier: str | None = None


class ParsedItemResult(BaseModel):
    item_key: str
    status: Literal[
        "succeeded",
        "failed_retryable",
        "retryable_after_modification",
        "failed_terminal",
        "expired",
    ]
    output_text: str | None = None
    finish_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    usage: NormalizedUsage = Field(default_factory=NormalizedUsage)
    raw_json: str = "{}"


class RemoteSnapshot(BaseModel):
    remote_state: str
    is_terminal: bool
    succeeded_count: int = 0
    failed_count: int = 0
    expired_count: int = 0
    output_refs: list[str] = Field(default_factory=list)
    error_refs: list[str] = Field(default_factory=list)
    retry_after_s: float | None = None


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()

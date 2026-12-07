"""SQLite schema DDL and mutable column allowlist for onechat.batching."""

from __future__ import annotations

BATCH_SCHEMA_VERSION = 1

MUTABLE_JOB_COLUMNS: frozenset[str] = frozenset(
    {
        "remote_file_id",
        "remote_batch_id",
        "input_jsonl_path",
        "output_path",
        "error_path",
        "poll_attempts",
        "next_poll_at",
        "max_cost_usd",
        "total_cost_usd",
        "last_error",
    }
)

BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_jobs (
    batch_id         TEXT PRIMARY KEY,
    intent_id        TEXT UNIQUE NOT NULL,
    group_id         TEXT,
    parent_batch_id  TEXT REFERENCES batch_jobs(batch_id),
    attempt          INTEGER NOT NULL DEFAULT 1,
    retry_budget     INTEGER NOT NULL DEFAULT 2,
    provider         TEXT NOT NULL,
    model            TEXT NOT NULL,
    endpoint         TEXT NOT NULL DEFAULT '/v1/chat/completions',
    state            TEXT NOT NULL,
    remote_file_id   TEXT,
    remote_batch_id  TEXT,
    input_jsonl_path TEXT,
    output_path      TEXT,
    error_path       TEXT,
    poll_attempts    INTEGER NOT NULL DEFAULT 0,
    next_poll_at     REAL NOT NULL DEFAULT 0,
    lease_owner      TEXT,
    lease_until      REAL NOT NULL DEFAULT 0,
    max_cost_usd     REAL,
    total_cost_usd   REAL NOT NULL DEFAULT 0.0,
    usage_recorded   INTEGER NOT NULL DEFAULT 0,
    run_id           TEXT,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_remote_unique
    ON batch_jobs(provider, remote_batch_id) WHERE remote_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_batch_poll
    ON batch_jobs(state, next_poll_at, lease_until);
CREATE TABLE IF NOT EXISTS batch_items (
    batch_id            TEXT NOT NULL REFERENCES batch_jobs(batch_id) ON DELETE CASCADE,
    item_key            TEXT NOT NULL,
    caller_custom_id    TEXT NOT NULL,
    request_json        TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'pending',
    output_text         TEXT,
    finish_reason       TEXT,
    error_code          TEXT,
    error_message       TEXT,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_usd            REAL NOT NULL DEFAULT 0.0,
    raw_response_json   TEXT,
    PRIMARY KEY (batch_id, item_key),
    UNIQUE (batch_id, caller_custom_id)
);
CREATE TABLE IF NOT EXISTS batch_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   TEXT NOT NULL REFERENCES batch_jobs(batch_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    detail     TEXT,
    created_at TEXT NOT NULL
);
"""

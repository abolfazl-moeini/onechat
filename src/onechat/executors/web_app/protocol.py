"""Bounded local bridge protocol shared by the host and browser extension."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ...contracts import WEB_APP_PROFILE_MODES

PROTOCOL_VERSION = 1
HOST_NAME = "com.onechat.web_bridge"
MAX_NATIVE_FRAME_BYTES = 900_000
MAX_WEB_PROMPT_CHARS = 64_000
MAX_WEB_REPLY_CHARS = 256_000
CONVERSATION_ID_RES: dict[str, re.Pattern[str]] = {
    "grok_web": re.compile(r"(?:c|chat)/[A-Za-z0-9_-]{4,128}\Z"),
    "chatgpt_web": re.compile(r"[A-Za-z0-9-]{8,128}\Z"),
    "perplexity_web": re.compile(r"[A-Za-z0-9._-]{4,200}\Z"),
    "deepseek_web": re.compile(r"[A-Za-z0-9-]{8,128}\Z"),
}


def _json_bytes(payload: dict[str, Any]) -> bytes:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("frame payload must be JSON serializable") from exc
    if len(encoded) > MAX_NATIVE_FRAME_BYTES:
        raise ValueError("native frame exceeds maximum size")
    return encoded


def encode_frame(payload: dict[str, Any]) -> bytes:
    encoded = _json_bytes(payload)
    return len(encoded).to_bytes(4, "little") + encoded


def _decode_frame(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid native frame JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("native frame payload must be an object")
    return value


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise EOFError("truncated native frame header") from exc
    length = int.from_bytes(header, "little")
    if length > MAX_NATIVE_FRAME_BYTES:
        raise ValueError("native frame exceeds maximum size")
    try:
        body = await reader.readexactly(length)
    except asyncio.IncompleteReadError as exc:
        raise EOFError("truncated native frame body") from exc
    return _decode_frame(body)


async def write_frame(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    writer.write(encode_frame(payload))
    await writer.drain()


def _read_exact_sync(stream: BinaryIO, length: int, *, eof_ok: bool = False) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = stream.read(length - len(chunks))
        if not chunk:
            if eof_ok and not chunks:
                return None
            raise EOFError("truncated native frame")
        chunks.extend(chunk)
    return bytes(chunks)


def read_frame_sync(stream: BinaryIO) -> dict[str, Any] | None:
    header = _read_exact_sync(stream, 4, eof_ok=True)
    if header is None:
        return None
    length = int.from_bytes(header, "little")
    if length > MAX_NATIVE_FRAME_BYTES:
        raise ValueError("native frame exceeds maximum size")
    body = _read_exact_sync(stream, length)
    assert body is not None
    return _decode_frame(body)


def write_frame_sync(stream: BinaryIO, payload: dict[str, Any]) -> None:
    frame = encode_frame(payload)
    view = memoryview(frame)
    while view:
        written = stream.write(view)
        if written is None:
            return
        if written <= 0:
            raise OSError("could not write native frame")
        view = view[written:]
    if hasattr(stream, "flush"):
        stream.flush()


def validate_conversation_id(site: str, conv_id: str | None) -> str | None:
    if conv_id is None:
        return None
    pattern = CONVERSATION_ID_RES.get(site)
    if pattern is None or not pattern.fullmatch(conv_id):
        raise ValueError("invalid conversation_id for web app profile")
    return conv_id


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class BridgeInfo(_Message):
    protocol_version: Literal[PROTOCOL_VERSION] = PROTOCOL_VERSION
    pid: int = Field(gt=0)
    transport: Literal["unix", "tcp"]
    socket_path: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    token: str | None = None

    @model_validator(mode="after")
    def _validate_shape(self) -> BridgeInfo:
        if self.transport == "unix":
            if (
                not self.socket_path
                or not self.socket_path.startswith("/")
                or any(value is not None for value in (self.host, self.port, self.token))
            ):
                raise ValueError("unix bridge requires only an absolute path")
        elif (
            self.host != "127.0.0.1"
            or self.port is None
            or self.socket_path is not None
            or self.token is None
            or re.fullmatch(r"[0-9a-f]{64}", self.token) is None
        ):
            raise ValueError("tcp bridge requires loopback host, port, and 32-byte hex token")
        return self


class HelloMessage(_Message):
    type: Literal["hello"] = "hello"
    protocol_version: Literal[PROTOCOL_VERSION] = PROTOCOL_VERSION
    token: str | None = None


class HelloAckMessage(_Message):
    type: Literal["hello_ack"] = "hello_ack"
    ok: bool
    extension_connected: bool = False
    host_pid: int | None = None
    error: str | None = None


class PingMessage(_Message):
    id: str
    type: Literal["ping"] = "ping"


class PongMessage(_Message):
    id: str
    type: Literal["pong"] = "pong"
    ok: bool
    extension_version: str | None = None
    sites: list[str] = Field(default_factory=list)


class SiteStatusMessage(_Message):
    id: str
    type: Literal["site_status"] = "site_status"
    site: str


class SiteStatusResultMessage(_Message):
    id: str
    type: Literal["site_status_result"] = "site_status_result"
    ok: bool
    site: str
    has_managed_tab: bool
    busy: bool


class RunTurnMessage(_Message):
    id: str
    type: Literal["run_turn"] = "run_turn"
    site: str
    mode: str
    prompt: str
    conversation_id: str | None = None
    timeout_s: int = Field(ge=1, le=1800)

    @field_validator("site")
    @classmethod
    def _site(cls, value: str) -> str:
        if value not in WEB_APP_PROFILE_MODES:
            raise ValueError("unknown web app profile")
        return value

    @field_validator("mode")
    @classmethod
    def _mode(cls, value: str, info) -> str:
        site = info.data.get("site")
        if site and value not in WEB_APP_PROFILE_MODES[site]:
            raise ValueError("unsupported mode for web app profile")
        return value

    @field_validator("prompt")
    @classmethod
    def _prompt(cls, value: str) -> str:
        if not value.strip() or len(value) > MAX_WEB_PROMPT_CHARS:
            raise ValueError("prompt must be non-blank and within the web prompt limit")
        return value

    @model_validator(mode="after")
    def _conversation(self) -> RunTurnMessage:
        validate_conversation_id(self.site, self.conversation_id)
        return self


class ProgressMessage(_Message):
    id: str
    type: Literal["progress"] = "progress"
    stage: str = Field(max_length=64)
    message: str = Field(max_length=1024)


class TurnResultMessage(_Message):
    id: str
    type: Literal["turn_result"] = "turn_result"
    status: Literal[
        "ok",
        "auth_required",
        "quota_exceeded",
        "stale_conversation",
        "prompt_too_large",
        "site_unavailable",
        "timeout",
        "cancelled",
        "error",
    ]
    text: str = Field(default="", max_length=MAX_WEB_REPLY_CHARS)
    conversation_id: str | None = Field(default=None, max_length=256)
    observed_model: str | None = Field(default=None, max_length=256)
    retry_after_s: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=2048)
    truncated: bool = False


class CancelTurnMessage(_Message):
    id: str
    type: Literal["cancel_turn"] = "cancel_turn"
    target_id: str
    site: str


class CancelResultMessage(_Message):
    id: str
    type: Literal["cancel_result"] = "cancel_result"
    ok: bool
    stopped: bool

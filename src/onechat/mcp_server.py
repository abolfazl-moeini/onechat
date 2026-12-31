"""Zero-extra-dependency local stdio MCP server for Gemini.app and other MCP clients."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import math
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .cli_doctor import _explain_specs, _resolve_explain_cands, _score_cand
from .contracts import NoExecutorAvailable, SessionBusy
from .redact import make_diagnostic_redactor, make_redactor, redact_diagnostic, redact_tree
from .sdk import OneChatClient

SUPPORTED_PROTOCOLS: tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]
MAX_LINE_BYTES = 16 * 1024 * 1024


def _server_version() -> str:
    try:
        return importlib.metadata.version("onechat-cli")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0-dev"


def _negotiate_protocol(requested: object) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOLS:
        return requested
    return LATEST_PROTOCOL


@dataclass(frozen=True)
class McpServerConfig:
    config_path: Path | None = None
    default_workdir: Path | None = None
    allowed_roots: tuple[Path, ...] = ()
    default_timeout_s: int = 300
    max_reply_chars: int = 64_000
    max_turn_chars: int = 4_000
    client_factory: Callable[[], OneChatClient] | None = None


def _clamp_limit(v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError("limit must be an integer")
    return max(1, min(100, v))


def _check_non_blank_str(v: str, field_name: str) -> str:
    if not v.strip():
        raise ValueError(f"{field_name} must not be blank")
    return v


def _check_opt_non_blank_str(v: str | None, field_name: str, *, strip: bool = False) -> str | None:
    if v is None:
        return None
    if not v.strip():
        raise ValueError(f"{field_name} must not be blank")
    return v.strip() if strip else v


def _check_opt_strict_int(v: object, field_name: str) -> object:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{field_name} must be an integer")
    return v


def _check_skills(v: list[str] | None) -> list[str] | None:
    if v is None:
        return None
    cleaned = [s.strip() for s in v if isinstance(s, str) and s.strip()]
    if len(cleaned) != len(v):
        raise ValueError("skills must not contain blank items")
    return cleaned


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class AskArgs(_StrictModel):
    prompt: str
    workdir: str | None = None
    session_id: str | None = None
    new_session: bool = False
    capability: Literal["auto", "chat", "code"] = "auto"
    tier: Literal["auto", "low", "medium", "high", "max"] = "auto"
    executor: str | None = None
    role: str | None = None
    model: str | None = None
    skills: list[str] | None = None
    allow_fallback: bool = True
    timeout_s: int | None = Field(default=None, ge=1, le=1800)

    @field_validator("prompt")
    @classmethod
    def _prompt_non_blank(cls, v: str) -> str:
        return _check_non_blank_str(v, "prompt")

    @field_validator("workdir")
    @classmethod
    def _workdir_non_blank(cls, v: str | None) -> str | None:
        return _check_opt_non_blank_str(v, "workdir")

    @field_validator("session_id")
    @classmethod
    def _session_id_non_blank(cls, v: str | None) -> str | None:
        return _check_opt_non_blank_str(v, "session_id")

    @field_validator("executor", "role", "model")
    @classmethod
    def _opt_ident_non_blank(cls, v: str | None, info: Any) -> str | None:
        return _check_opt_non_blank_str(v, info.field_name or "field", strip=True)

    @field_validator("timeout_s", mode="before")
    @classmethod
    def _timeout_strict_int(cls, v: object) -> object:
        return _check_opt_strict_int(v, "timeout_s")

    @field_validator("skills")
    @classmethod
    def _skills_non_blank(cls, v: list[str] | None) -> list[str] | None:
        return _check_skills(v)

    @model_validator(mode="after")
    def _exclusive_session(self) -> AskArgs:
        if self.new_session and self.session_id:
            raise ValueError("new_session and session_id cannot both be set")
        return self


class SessionsListArgs(_StrictModel):
    limit: int = 20
    workdir: str | None = None

    @field_validator("limit", mode="before")
    @classmethod
    def _clamp(cls, v: object) -> int:
        return _clamp_limit(v)

    @field_validator("workdir")
    @classmethod
    def _workdir_non_blank(cls, v: str | None) -> str | None:
        return _check_opt_non_blank_str(v, "workdir")


class SessionShowArgs(_StrictModel):
    session_id: str
    limit: int = 20

    @field_validator("session_id")
    @classmethod
    def _sid_non_blank(cls, v: str) -> str:
        return _check_non_blank_str(v, "session_id")

    @field_validator("limit", mode="before")
    @classmethod
    def _clamp(cls, v: object) -> int:
        return _clamp_limit(v)


class ExecutorsListArgs(_StrictModel):
    pass


class ExplainArgs(_StrictModel):
    prompt: str
    workdir: str | None = None
    role: str | None = None
    tier: Literal["auto", "low", "medium", "high", "max"] = "auto"
    capability: Literal["auto", "chat", "code"] = "auto"
    skills: list[str] | None = None

    @field_validator("prompt")
    @classmethod
    def _prompt_non_blank(cls, v: str) -> str:
        return _check_non_blank_str(v, "prompt")

    @field_validator("workdir")
    @classmethod
    def _workdir_non_blank(cls, v: str | None) -> str | None:
        return _check_opt_non_blank_str(v, "workdir")

    @field_validator("role")
    @classmethod
    def _role_non_blank(cls, v: str | None) -> str | None:
        return _check_opt_non_blank_str(v, "role", strip=True)

    @field_validator("skills")
    @classmethod
    def _skills_non_blank(cls, v: list[str] | None) -> list[str] | None:
        return _check_skills(v)


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "onechat_ask",
        "description": (
            "Run one turn in a persistent onechat session (supports failover, "
            "handoff, and session continuity across configured AI backends)."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "User prompt for this turn."},
                "workdir": {"type": "string", "description": "Project working directory."},
                "session_id": {"type": "string", "description": "Explicit session id to resume."},
                "new_session": {
                    "type": "boolean",
                    "description": "Force creating a new session instead of continuing latest.",
                },
                "capability": {
                    "type": "string",
                    "enum": ["auto", "chat", "code"],
                    "description": "Turn capability (auto -> code for builder/code roles).",
                },
                "tier": {
                    "type": "string",
                    "enum": ["auto", "low", "medium", "high", "max"],
                    "description": "Reasoning/cost tier override.",
                },
                "executor": {"type": "string", "description": "Pin a specific executor id."},
                "role": {"type": "string", "description": "Target role (e.g. builder, reviewer)."},
                "model": {"type": "string", "description": "Model filter or pin."},
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Explicit skill tags for routing.",
                },
                "allow_fallback": {
                    "type": "boolean",
                    "description": "Allow failover to another executor on error/quota.",
                },
                "timeout_s": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1800,
                    "description": "Timeout in seconds for this turn.",
                },
            },
        },
    },
    {
        "name": "onechat_sessions_list",
        "description": "List persisted onechat sessions, optionally filtered by workdir.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum number of sessions to return (1-100).",
                },
                "workdir": {"type": "string", "description": "Optional workdir filter."},
            },
        },
    },
    {
        "name": "onechat_session_show",
        "description": "Return the most recent turns of a persisted onechat session.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string", "description": "Session id to inspect."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Number of most recent turns to return (1-100).",
                },
            },
        },
    },
    {
        "name": "onechat_executors_list",
        "description": (
            "List configured executors with availability, usability, active cooldowns, "
            "and 24-hour request counts (secrets and env vars are never returned)."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "onechat_explain",
        "description": (
            "Explain candidate selection, detected skills, and resolved tier without calling LLMs."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "Prompt to evaluate."},
                "workdir": {"type": "string", "description": "Project working directory."},
                "role": {"type": "string", "description": "Optional target role."},
                "tier": {
                    "type": "string",
                    "enum": ["auto", "low", "medium", "high", "max"],
                    "description": "Optional tier override.",
                },
                "capability": {
                    "type": "string",
                    "enum": ["auto", "chat", "code"],
                    "description": "Capability filter.",
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional explicit skill tags.",
                },
            },
        },
    },
]

_KNOWN_TOOLS = frozenset(t["name"] for t in TOOL_DEFINITIONS)


def _resolve_existing_dir(raw: str | Path, allowed_roots: tuple[Path, ...]) -> Path:
    resolved = Path(raw).expanduser().resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"workdir does not exist or is not a directory: {raw}")
    if allowed_roots and not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError("workdir is outside allowed roots")
    return resolved


def _is_within_roots(raw: str | Path, allowed_roots: tuple[Path, ...]) -> bool:
    if not allowed_roots:
        return True
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def _resolve_capability(role: str | None, capability: str) -> str:
    if capability == "auto":
        return "code" if role in ("builder", "code") else "chat"
    return capability


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _valid_req_id(req_id: Any) -> bool:
    if req_id is None or isinstance(req_id, str):
        return True
    if isinstance(req_id, bool):
        return False
    if isinstance(req_id, int):
        return True
    return isinstance(req_id, float) and math.isfinite(req_id)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}, ensure_ascii=False)


def _jsonrpc_error(req_id: Any, code: int, message: str) -> str:
    return json.dumps(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        ensure_ascii=False,
    )


class OneChatMcpServer:
    """Stateful-per-process MCP JSON-RPC dispatcher with lazy OneChatClient init."""

    def __init__(self, cfg: McpServerConfig) -> None:
        self._cfg = cfg
        self._client: OneChatClient | None = None
        self._redact: Callable[[str], str] = make_redactor([])
        self._diag_redact: Callable[[str], str] = redact_diagnostic

    def _get_client(self) -> OneChatClient:
        if self._client is None:
            if self._cfg.client_factory is not None:
                client = self._cfg.client_factory()
            else:
                client = OneChatClient(config_path=self._cfg.config_path)
            try:
                api_key_envs = sorted(
                    {s.api_key_env for s in client.config.executors if s.api_key_env}
                )
                secret_values = [v for s in client.config.executors for v in s.env.values() if v]
                self._redact = make_redactor(api_key_envs, extra_values=secret_values)
                self._diag_redact = make_diagnostic_redactor(
                    api_key_envs, extra_values=secret_values
                )
            except Exception:
                with contextlib.suppress(Exception):
                    client.close()
                raise
            self._client = client
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    def _ok(self, payload: dict[str, Any]) -> dict[str, Any]:
        safe = redact_tree(payload, self._redact)
        return {
            "content": [{"type": "text", "text": json.dumps(safe, ensure_ascii=False)}],
            "isError": False,
        }

    def _err(self, message: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": self._diag_redact(message)}],
            "isError": True,
        }

    async def handle_line(self, raw_line: str) -> str | None:
        stripped = raw_line.strip()
        if not stripped:
            return None
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            return _jsonrpc_error(None, -32700, "parse error")

        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            raw_id = msg.get("id") if isinstance(msg, dict) else None
            safe_id = raw_id if _valid_req_id(raw_id) else None
            return _jsonrpc_error(safe_id, -32600, "invalid request")

        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg["method"]
        params = msg.get("params")

        if not has_id:
            return None
        if not _valid_req_id(req_id):
            return _jsonrpc_error(
                None, -32600, "invalid request: id must be string, number, or null"
            )
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "params must be an object")
        params_dict = params or {}

        if method == "initialize":
            proto = _negotiate_protocol(params_dict.get("protocolVersion"))
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "onechat", "version": _server_version()},
                },
            )
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            return await self._handle_tool_call(req_id, params_dict)
        return _jsonrpc_error(req_id, -32601, f"method not found: {method}")

    async def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> str:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or name not in _KNOWN_TOOLS:
            return _jsonrpc_error(req_id, -32602, f"unknown tool: {name!r}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "arguments must be an object")

        try:
            client = self._get_client()
        except Exception as exc:  # noqa: BLE001 - report config/init failures cleanly
            return _jsonrpc_result(req_id, self._err(f"{type(exc).__name__}: {exc}"))

        try:
            if name == "onechat_ask":
                res = await self._tool_ask(client, AskArgs.model_validate(arguments))
            elif name == "onechat_sessions_list":
                res = self._tool_sessions_list(client, SessionsListArgs.model_validate(arguments))
            elif name == "onechat_session_show":
                res = self._tool_session_show(client, SessionShowArgs.model_validate(arguments))
            elif name == "onechat_executors_list":
                res = self._tool_executors_list(client, ExecutorsListArgs.model_validate(arguments))
            else:
                res = self._tool_explain(client, ExplainArgs.model_validate(arguments))
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in exc.errors()
            )
            return _jsonrpc_result(req_id, self._err(f"invalid arguments: {details}"))
        except NoExecutorAvailable as exc:
            msg = (
                f"no executor available (retry_at={exc.retry_at})"
                if exc.retry_at is not None
                else "no executor available"
            )
            return _jsonrpc_result(req_id, self._err(msg))
        except (SessionBusy, ValueError) as exc:
            return _jsonrpc_result(req_id, self._err(str(exc)))
        except Exception as exc:  # noqa: BLE001 - keep stdio loop alive on unexpected errors
            return _jsonrpc_result(req_id, self._err(f"{type(exc).__name__}: {exc}"))

        return _jsonrpc_result(req_id, res)

    async def _tool_ask(self, client: OneChatClient, args: AskArgs) -> dict[str, Any]:
        if args.workdir is not None:
            wd = _resolve_existing_dir(args.workdir, self._cfg.allowed_roots)
        elif args.session_id is not None:
            existing = client.store.get_session(args.session_id)
            if existing and existing.get("workdir"):
                wd = _resolve_existing_dir(str(existing["workdir"]), self._cfg.allowed_roots)
            else:
                wd = _resolve_existing_dir(
                    self._cfg.default_workdir or Path.cwd(), self._cfg.allowed_roots
                )
        else:
            wd = _resolve_existing_dir(
                self._cfg.default_workdir or Path.cwd(), self._cfg.allowed_roots
            )

        sess = client.session(
            workdir=str(wd),
            session_id=args.session_id,
            continue_latest=not args.new_session and args.session_id is None,
        )
        reply = await sess.ask(
            args.prompt,
            tier=args.tier,
            executor=args.executor,
            role=args.role,
            model=args.model,
            capability=_resolve_capability(args.role, args.capability),
            skills=args.skills,
            allow_fallback=args.allow_fallback,
            timeout_s=args.timeout_s or self._cfg.default_timeout_s,
        )
        text, local_truncated = _truncate(reply.text, self._cfg.max_reply_chars)
        return self._ok(
            {
                "text": text,
                "truncated": bool(reply.truncated or local_truncated),
                "session_id": reply.session_id,
                "executor_id": reply.executor_id,
                "family": reply.family,
                "stop": str(reply.stop),
                "continuity_mode": reply.continuity_mode,
                "switched_from": list(reply.switched_from),
                "turn_idx": reply.turn_idx,
                "served_model": reply.served_model,
                "workdir": str(wd),
            }
        )

    def _tool_sessions_list(self, client: OneChatClient, args: SessionsListArgs) -> dict[str, Any]:
        filter_wd = (
            _resolve_existing_dir(args.workdir, self._cfg.allowed_roots)
            if args.workdir is not None
            else None
        )
        matched: list[dict[str, Any]] = []
        for row in client.store.list_sessions():
            row_wd = row.get("workdir")
            if self._cfg.allowed_roots and (
                not row_wd or not _is_within_roots(row_wd, self._cfg.allowed_roots)
            ):
                continue
            if filter_wd is not None:
                if not row_wd:
                    continue
                try:
                    if Path(str(row_wd)).expanduser().resolve() != filter_wd:
                        continue
                except OSError:
                    continue
            matched.append(row)

        return self._ok(
            {
                "sessions": [
                    {
                        "id": r["id"],
                        "title": r.get("title") or "",
                        "workdir": r.get("workdir") or "",
                        "created_at": r.get("created_at"),
                    }
                    for r in matched[: args.limit]
                ],
                "total": len(matched),
            }
        )

    def _tool_session_show(self, client: OneChatClient, args: SessionShowArgs) -> dict[str, Any]:
        sess = client.store.get_session(args.session_id)
        if sess is None:
            return self._err(f"unknown session: {args.session_id}")
        if self._cfg.allowed_roots:
            row_wd = sess.get("workdir")
            if not row_wd or not _is_within_roots(str(row_wd), self._cfg.allowed_roots):
                return self._err("session workdir is outside allowed roots")
        all_turns = client.store.turns(args.session_id)
        selected = all_turns[-args.limit :]
        turns_out: list[dict[str, Any]] = []
        for t in selected:
            txt, trunc = _truncate(str(t.get("text") or ""), self._cfg.max_turn_chars)
            turns_out.append(
                {
                    "idx": t["idx"],
                    "role": t["role"],
                    "executor_id": t.get("executor_id") or "",
                    "text": txt,
                    "truncated": trunc,
                }
            )
        return self._ok(
            {
                "session_id": args.session_id,
                "workdir": sess.get("workdir") or "",
                "total_turns": len(all_turns),
                "returned_turns": len(selected),
                "turns": turns_out,
            }
        )

    def _tool_executors_list(
        self, client: OneChatClient, _args: ExecutorsListArgs
    ) -> dict[str, Any]:
        now = time.time()
        effective = {s.id: s for s in _explain_specs(client)[0]}
        rows: list[dict[str, Any]] = []
        for spec in client.config.executors:
            executor = client.executors.get(spec.id)
            eff_spec = effective.get(spec.id, spec)
            cd = client.store.get_cooldown(spec.id)
            cd_active = bool(cd is not None and cd["until_ts"] > now)
            rows.append(
                {
                    "id": spec.id,
                    "kind": spec.kind,
                    "model": spec.model,
                    "tier": int(spec.tier),
                    "cost": spec.cost.value,
                    "family": spec.family,
                    "capabilities": sorted(c.value for c in spec.capabilities),
                    "available": bool(executor and executor.available()),
                    "usable": bool(executor and client.router._usable(eff_spec)),
                    "cooldown_active": cd_active,
                    "cooldown_until": cd["until_ts"] if cd_active else None,
                    "cooldown_reason": cd.get("reason") if cd_active else None,
                    "requests_24h": client.store.usage_count(spec.id, now - 86400),
                }
            )
        return self._ok({"executors": rows})

    def _tool_explain(self, client: OneChatClient, args: ExplainArgs) -> dict[str, Any]:
        wd = _resolve_existing_dir(
            args.workdir or self._cfg.default_workdir or Path.cwd(), self._cfg.allowed_roots
        )
        skills, tier, cands, roles, skill_cfg = _resolve_explain_cands(
            client, args.prompt, args.role, args.tier, wd, args.skills, args.capability
        )
        candidates: list[dict[str, Any]] = []
        for spec in cands:
            cs = _score_cand(spec, skills, skill_cfg, roles, args.role, client.config.model_scores)
            candidates.append(
                {
                    "id": spec.id,
                    "model": spec.model,
                    "model_key": spec.model_key,
                    "tier": int(spec.tier),
                    "priority": spec.priority,
                    "score": cs.final_score,
                    "weak": cs.is_weak,
                    "rated": cs.is_rated,
                }
            )
        return self._ok(
            {
                "prompt": args.prompt,
                "workdir": str(wd),
                "detected_skills": list(skills),
                "resolved_tier": int(tier),
                "candidates": candidates,
            }
        )


def _write_protocol_line(out_stream: TextIO, line: str) -> bool:
    try:
        out_stream.write(line + "\n")
        out_stream.flush()
    except BrokenPipeError:
        return False
    return True


async def serve_streams(in_stream: TextIO, out_stream: TextIO, cfg: McpServerConfig) -> None:
    """Serve MCP JSON-RPC lines from text streams (used by tests and fallback stdio)."""
    server = OneChatMcpServer(cfg)
    try:
        for raw_line in in_stream:
            reply = await server.handle_line(raw_line)
            if reply is not None and not _write_protocol_line(out_stream, reply):
                break
    finally:
        await server.aclose()


async def _read_bounded_line(reader: asyncio.StreamReader) -> tuple[bytes | None, bool]:
    """Read one line up to reader limit; drain oversized lines without eating the next one."""
    try:
        return await reader.readuntil(b"\n"), False
    except asyncio.IncompleteReadError as exc:
        return exc.partial, False
    except asyncio.LimitOverrunError as exc:
        consumed = await reader.readexactly(exc.consumed)
        while not consumed.endswith(b"\n"):
            try:
                consumed = await reader.readuntil(b"\n")
            except asyncio.LimitOverrunError as more:
                consumed = await reader.readexactly(more.consumed)
            except asyncio.IncompleteReadError:
                break
        return None, True


async def _serve_stdio_async(protocol_out: TextIO, cfg: McpServerConfig) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_LINE_BYTES)
    server = OneChatMcpServer(cfg)
    main_task = asyncio.current_task()
    active_task: asyncio.Task[str | None] | None = None

    def _on_signal() -> None:
        if main_task is not None and not main_task.done():
            main_task.cancel()

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, ValueError):
            loop.add_signal_handler(sig, _on_signal)
            installed_signals.append(sig)

    transport: asyncio.BaseTransport | None = None
    try:
        try:
            transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
            )
        except (OSError, ValueError, NotImplementedError):
            for raw_line in sys.stdin:
                if len(raw_line.encode("utf-8")) > MAX_LINE_BYTES:
                    err_reply = _jsonrpc_error(
                        None, -32600, "invalid request: line exceeds max size"
                    )
                    if not _write_protocol_line(protocol_out, err_reply):
                        break
                    continue
                active_task = asyncio.create_task(server.handle_line(raw_line))
                reply = await active_task
                active_task = None
                if reply is not None and not _write_protocol_line(protocol_out, reply):
                    break
            return

        while True:
            raw_bytes, oversized = await _read_bounded_line(reader)
            if oversized:
                err_reply = _jsonrpc_error(None, -32600, "invalid request: line exceeds max size")
                if not _write_protocol_line(protocol_out, err_reply):
                    break
                continue
            if not raw_bytes:
                break
            raw_line = raw_bytes.decode("utf-8", errors="replace")
            active_task = asyncio.create_task(server.handle_line(raw_line))
            reply = await active_task
            active_task = None
            if reply is not None and not _write_protocol_line(protocol_out, reply):
                break
    except asyncio.CancelledError:
        pass
    finally:
        if active_task is not None and not active_task.done():
            active_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await active_task
        if transport is not None:
            transport.close()
        for sig in installed_signals:
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(sig)
        await server.aclose()


def serve_stdio(cfg: McpServerConfig) -> None:
    """Run MCP stdio server with stdout strictly isolated for JSON-RPC framing."""
    protocol_out = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        asyncio.run(_serve_stdio_async(protocol_out, cfg))

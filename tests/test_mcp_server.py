"""Hermetic offline tests for onechat.mcp_server (local stdio MCP server)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from router_fakes import FakeExecutor, fake_executors_factory, write_user_config

from onechat.contracts import Capability, CostClass, ExecutorSpec, Tier, TurnResult
from onechat.mcp_server import McpServerConfig, OneChatMcpServer, serve_streams
from onechat.sdk import OneChatClient


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: int | str = 1) -> str:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


def _notif(method: str, params: dict[str, Any] | None = None) -> str:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


async def _run_session(lines: list[str], cfg: McpServerConfig) -> list[dict[str, Any]]:
    in_buf = io.StringIO("\n".join(lines) + "\n")
    out_buf = io.StringIO()
    await serve_streams(in_buf, out_buf, cfg)
    out_lines = [ln for ln in out_buf.getvalue().splitlines() if ln.strip()]
    return [json.loads(ln) for ln in out_lines]


def _make_cfg(
    client: OneChatClient | None = None,
    *,
    allowed_roots: tuple[Path, ...] = (),
    default_workdir: Path | None = None,
    max_reply_chars: int = 64_000,
    max_turn_chars: int = 4_000,
    factory: Any = None,
) -> McpServerConfig:
    return McpServerConfig(
        allowed_roots=tuple(p.expanduser().resolve() for p in allowed_roots),
        default_workdir=default_workdir.expanduser().resolve() if default_workdir else None,
        max_reply_chars=max_reply_chars,
        max_turn_chars=max_turn_chars,
        client_factory=factory or (lambda: client),
    )


def _tool_payload(resp: dict[str, Any]) -> tuple[bool, Any]:
    result = resp["result"]
    is_err = bool(result.get("isError", False))
    text = result["content"][0]["text"]
    if is_err:
        return True, text
    return False, json.loads(text)


# 1. Protocol handshake & version negotiation
async def test_initialize_protocol_negotiation(tmp_path: Path) -> None:
    cfg = _make_cfg(factory=lambda: (_ for _ in ()).throw(AssertionError("should not init")))
    resps = await _run_session(
        [
            _rpc("initialize", {"protocolVersion": "2025-11-25"}, req_id=1),
            _rpc("initialize", {"protocolVersion": "2024-11-05"}, req_id="s-2"),
            _rpc("initialize", {"protocolVersion": "2099-01-01"}, req_id=3),
        ],
        cfg,
    )
    assert len(resps) == 3
    assert resps[0]["id"] == 1
    assert resps[0]["result"]["protocolVersion"] == "2025-11-25"
    assert resps[0]["result"]["capabilities"] == {"tools": {}}
    assert resps[0]["result"]["serverInfo"]["name"] == "onechat"
    assert resps[0]["result"]["serverInfo"]["version"]

    assert resps[1]["id"] == "s-2"
    assert resps[1]["result"]["protocolVersion"] == "2024-11-05"

    assert resps[2]["id"] == 3
    assert resps[2]["result"]["protocolVersion"] == "2025-11-25"


# 2. Notifications & ping
async def test_notifications_and_ping() -> None:
    cfg = _make_cfg(factory=lambda: (_ for _ in ()).throw(AssertionError("should not init")))
    resps = await _run_session(
        [
            _notif("notifications/initialized"),
            _notif("notifications/cancelled", {"requestId": 1}),
            _rpc("ping", req_id=9),
        ],
        cfg,
    )
    assert resps == [{"jsonrpc": "2.0", "id": 9, "result": {}}]


# 3. JSON-RPC error codes
async def test_jsonrpc_error_codes() -> None:
    cfg = _make_cfg(factory=lambda: (_ for _ in ()).throw(AssertionError("should not init")))
    resps = await _run_session(
        [
            "{not valid json",
            json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]),
            json.dumps({"jsonrpc": "2.0", "id": 2}),
            _rpc("unknown/method", req_id=3),
            _rpc("tools/call", {"name": "no_such_tool", "arguments": {}}, req_id=4),
        ],
        cfg,
    )
    assert [r["error"]["code"] for r in resps] == [-32700, -32600, -32600, -32601, -32602]
    assert resps[0]["id"] is None
    assert resps[3]["id"] == 3
    assert resps[4]["id"] == 4


# 4. Lazy init on discovery
async def test_lazy_init_no_client_on_discovery() -> None:
    calls = 0

    def factory() -> OneChatClient:
        nonlocal calls
        calls += 1
        raise AssertionError("client_factory must not run during discovery")

    cfg = _make_cfg(factory=factory)
    resps = await _run_session(
        [
            _rpc("initialize", {"protocolVersion": "2025-11-25"}, req_id=1),
            _notif("notifications/initialized"),
            _rpc("ping", req_id=2),
            _rpc("tools/list", req_id=3),
        ],
        cfg,
    )
    assert calls == 0
    assert len(resps) == 3


# 5. tools/list schema contract
async def test_tools_list_schema_contract() -> None:
    cfg = _make_cfg(factory=lambda: (_ for _ in ()).throw(AssertionError("should not init")))
    resps = await _run_session([_rpc("tools/list", req_id=1)], cfg)
    tools = resps[0]["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "onechat_ask",
        "onechat_sessions_list",
        "onechat_session_show",
        "onechat_executors_list",
        "onechat_explain",
    ]
    by_name = {t["name"]: t for t in tools}
    for tool in tools:
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert "$defs" not in json.dumps(schema)
        assert "annotations" in tool
    assert by_name["onechat_ask"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": True,
    }
    for ro_name in (
        "onechat_sessions_list",
        "onechat_session_show",
        "onechat_executors_list",
        "onechat_explain",
    ):
        assert by_name[ro_name]["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }


# 6. onechat_ask fresh & follow-up without workdir uses stored session workdir
async def test_ask_fresh_and_session_followup_without_workdir(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    cfg = _make_cfg(client, default_workdir=other)

    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hello", "workdir": str(proj)}},
                req_id=1,
            )
        ],
        cfg,
    )
    is_err, payload1 = _tool_payload(resps[0])
    assert not is_err
    assert payload1["text"] == "fake answer a"
    assert payload1["workdir"] == str(proj.resolve())
    sid = payload1["session_id"]

    # Follow-up without workdir must reuse stored workdir (proj), not default_workdir (other).
    # Create a fresh client pointing at the same SQLite DB (simulating Gemini.app per-call spawn).
    client2 = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    resps2 = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "follow up", "session_id": sid}},
                req_id=2,
            )
        ],
        _make_cfg(client2, default_workdir=other),
    )
    is_err2, payload2 = _tool_payload(resps2[0])
    assert not is_err2
    assert payload2["session_id"] == sid
    assert payload2["workdir"] == str(proj.resolve())
    assert payload2["continuity_mode"] == "native_resume"


# 7. new_session creates distinct session; mutual exclusion with session_id
async def test_ask_new_session_and_mutual_exclusion(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    cfg = _make_cfg(client, default_workdir=proj)

    r1 = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "first"}},
                req_id=1,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "second", "new_session": True}},
                req_id=2,
            ),
            _rpc(
                "tools/call",
                {
                    "name": "onechat_ask",
                    "arguments": {
                        "prompt": "bad",
                        "new_session": True,
                        "session_id": "explicit-id",
                    },
                },
                req_id=3,
            ),
        ],
        cfg,
    )
    err1, p1 = _tool_payload(r1[0])
    err2, p2 = _tool_payload(r1[1])
    err3, p3 = _tool_payload(r1[2])
    assert not err1 and not err2
    assert p1["session_id"] != p2["session_id"]
    assert err3
    assert "new_session" in p3


# 8. capability="auto" & pinned allow_fallback=False
async def test_ask_capability_auto_and_pinned_no_fallback(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    def factory(config: Any) -> dict[str, Any]:
        return {
            "exec-a": FakeExecutor(
                config.executors[0],
                [TurnResult(stop="error", error="boom")],
                repeat_last=True,
            ),
            "exec-b": FakeExecutor(
                config.executors[1],
                [TurnResult(stop="done", text="fallback answer")],
                repeat_last=True,
            ),
        }

    client = OneChatClient._for_tests(tmp_path, factory)
    cfg = _make_cfg(client, default_workdir=proj)
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {
                    "name": "onechat_ask",
                    "arguments": {
                        "prompt": "code task",
                        "role": "builder",
                        "capability": "auto",
                        "executor": "exec-a",
                        "allow_fallback": False,
                    },
                },
                req_id=1,
            )
        ],
        cfg,
    )
    is_err, msg = _tool_payload(resps[0])
    assert is_err
    assert "no executor available" in msg.lower() or "boom" in msg.lower()
    assert client.executors["exec-b"].requests == []  # type: ignore[attr-defined]


# 9. NoExecutorAvailable (with retry_at) and SessionBusy
async def test_ask_no_executor_and_session_busy(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    now = time.time()
    client.store.set_cooldown("exec-a", now + 600, 1, "quota")
    client.store.set_cooldown("exec-b", now + 600, 1, "quota")

    r1 = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "workdir": str(proj)}},
                req_id=1,
            )
        ],
        _make_cfg(client),
    )
    err1, msg1 = _tool_payload(r1[0])
    assert err1
    assert "retry_at" in msg1

    # Clear cooldowns on a fresh client sharing the same DB, then acquire a lease for SessionBusy.
    client2 = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    client2.store.clear_cooldown(None)
    client2.store.create_session("busy-s", title="busy", workdir=str(proj.resolve()))
    client2.store.acquire_lease("busy-s", "other-owner", time.time() + 300, time.time())
    r2 = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "session_id": "busy-s"}},
                req_id=2,
            )
        ],
        _make_cfg(client2),
    )
    err2, msg2 = _tool_payload(r2[0])
    assert err2
    assert "busy" in msg2.lower()


# 10. Reply truncation
async def test_ask_reply_truncation(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "workdir": str(proj)}},
                req_id=1,
            )
        ],
        _make_cfg(client, max_reply_chars=10),
    )
    is_err, payload = _tool_payload(resps[0])
    assert not is_err
    assert len(payload["text"]) == 10
    assert payload["truncated"] is True


# 11. Validation & symlink escape
async def test_ask_validation_and_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = root / "escape"
    escape.symlink_to(outside)
    file_path = root / "f.txt"
    file_path.write_text("x", encoding="utf-8")

    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    cfg = _make_cfg(client, allowed_roots=(root,))
    cases = [
        {"prompt": "hi", "unknown_key": 1},
        {"prompt": "   "},
        {"prompt": "hi", "skills": ["python", "  "]},
        {"prompt": "hi", "workdir": str(root / "missing")},
        {"prompt": "hi", "workdir": str(file_path)},
        {"prompt": "hi", "workdir": str(escape)},
    ]
    resps = await _run_session(
        [
            _rpc("tools/call", {"name": "onechat_ask", "arguments": c}, req_id=i)
            for i, c in enumerate(cases, 1)
        ],
        cfg,
    )
    for resp in resps:
        is_err, _ = _tool_payload(resp)
        assert is_err


# 12. sessions_list filter, allowed_roots scope & limit clamp
async def test_sessions_list_filter_root_scope_and_limit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    p1 = root / "p1"
    p2 = root / "p2"
    outside = tmp_path / "outside"
    for d in (p1, p2, outside):
        d.mkdir(parents=True)

    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    client.store.create_session("s1", "one", str(p1.resolve()))
    client.store.create_session("s2", "two", str(p2.resolve()))
    client.store.create_session("s-out", "secret", str(outside.resolve()))

    cfg = _make_cfg(client, allowed_roots=(root,))
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_sessions_list", "arguments": {"limit": 500}},
                req_id=1,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_sessions_list", "arguments": {"workdir": str(p1), "limit": 0}},
                req_id=2,
            ),
        ],
        cfg,
    )
    err1, payload1 = _tool_payload(resps[0])
    assert not err1
    assert payload1["total"] == 2
    assert {s["id"] for s in payload1["sessions"]} == {"s1", "s2"}
    assert "created_at" in payload1["sessions"][0]
    assert "updated_at" not in payload1["sessions"][0]

    err2, payload2 = _tool_payload(resps[1])
    assert not err2
    assert payload2["total"] == 1
    assert len(payload2["sessions"]) == 1
    assert payload2["sessions"][0]["id"] == "s1"


# 13. session_show tail, truncation & root guard
async def test_session_show_tail_truncation_and_root_guard(tmp_path: Path) -> None:
    root = tmp_path / "root"
    inside = root / "inside"
    outside = tmp_path / "outside"
    inside.mkdir(parents=True)
    outside.mkdir(parents=True)

    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    client.store.create_session("s-in", "in", str(inside.resolve()))
    client.store.create_session("s-out", "out", str(outside.resolve()))
    for i in range(5):
        client.store.append_turn("s-in", i, "user", f"turn-{i}-" + "x" * 50, "exec-a", "done")

    cfg = _make_cfg(client, allowed_roots=(root,), max_turn_chars=12)
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_session_show", "arguments": {"session_id": "missing"}},
                req_id=1,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_session_show", "arguments": {"session_id": "s-out"}},
                req_id=2,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_session_show", "arguments": {"session_id": "s-in", "limit": 2}},
                req_id=3,
            ),
        ],
        cfg,
    )
    assert _tool_payload(resps[0])[0] is True
    assert _tool_payload(resps[1])[0] is True

    err3, payload3 = _tool_payload(resps[2])
    assert not err3
    assert payload3["total_turns"] == 5
    assert payload3["returned_turns"] == 2
    assert [t["idx"] for t in payload3["turns"]] == [3, 4]
    assert len(payload3["turns"][0]["text"]) == 12
    assert payload3["turns"][0]["truncated"] is True


# 14. executors_list cooldown & benchmark override
async def test_executors_list_cooldown_and_benchmark_override(tmp_path: Path) -> None:
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    client.config.benchmark.enabled = True
    now = time.time()
    client.store.set_cooldown("exec-a", now + 600, 2, "quota")
    client.store.record_usage(now, "exec-a", "s1", None, 10, 5, 0.0, "done")
    client.store.set_executor_override(
        "exec-b",
        status="down",
        enabled_override=0,
        priority_override=999,
        latency_s=None,
        detail="probe failed",
    )

    resps = await _run_session(
        [_rpc("tools/call", {"name": "onechat_executors_list", "arguments": {}}, req_id=1)],
        _make_cfg(client),
    )
    is_err, payload = _tool_payload(resps[0])
    assert not is_err
    by_id = {e["id"]: e for e in payload["executors"]}
    assert by_id["exec-a"]["cooldown_active"] is True
    assert by_id["exec-a"]["cooldown_reason"] == "quota"
    assert by_id["exec-a"]["requests_24h"] == 1
    assert by_id["exec-b"]["usable"] is False
    assert "env" not in by_id["exec-a"]


# 15. explain returns candidates without calling executor
async def test_explain_returns_candidates_without_calling_executor(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {
                    "name": "onechat_explain",
                    "arguments": {"prompt": "refactor python auth", "workdir": str(proj)},
                },
                req_id=1,
            )
        ],
        _make_cfg(client),
    )
    is_err, payload = _tool_payload(resps[0])
    assert not is_err
    assert payload["workdir"] == str(proj.resolve())
    assert len(payload["candidates"]) >= 1
    assert client.executors["exec-a"].requests == []  # type: ignore[attr-defined]
    assert client.executors["exec-b"].requests == []  # type: ignore[attr-defined]


# 15b. explain enforces allowed_roots (including symlink escape)
async def test_explain_enforces_allowed_roots(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = root / "escape"
    escape.symlink_to(outside)

    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    cfg = _make_cfg(client, allowed_roots=(root,))
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_explain", "arguments": {"prompt": "hi", "workdir": str(outside)}},
                req_id=1,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_explain", "arguments": {"prompt": "hi", "workdir": str(escape)}},
                req_id=2,
            ),
        ],
        cfg,
    )
    assert _tool_payload(resps[0])[0] is True
    assert _tool_payload(resps[1])[0] is True
    assert client.executors["exec-a"].requests == []  # type: ignore[attr-defined]
    assert client.executors["exec-b"].requests == []  # type: ignore[attr-defined]


# 15c. oversized line draining helper returns oversized flag without eating next line
async def test_read_bounded_line_discards_oversized_and_preserves_next() -> None:
    import asyncio

    from onechat.mcp_server import _read_bounded_line

    reader = asyncio.StreamReader(limit=32)
    reader.feed_data(b"a" * 100 + b"\n" + b'{"id":2}\n')
    reader.feed_eof()

    raw1, oversized1 = await _read_bounded_line(reader)
    raw2, oversized2 = await _read_bounded_line(reader)
    raw3, oversized3 = await _read_bounded_line(reader)

    assert raw1 is None and oversized1 is True
    assert raw2 == b'{"id":2}\n' and oversized2 is False
    assert raw3 == b"" and oversized3 is False


async def test_read_bounded_line_streaming_oversized_and_trailing_no_newline() -> None:
    import asyncio

    from onechat.mcp_server import _read_bounded_line

    reader = asyncio.StreamReader(limit=32)
    reader.feed_data(b"a" * 40)
    reader.feed_data(b"b" * 40 + b"\n" + b'{"id":3}')
    reader.feed_eof()

    raw1, oversized1 = await _read_bounded_line(reader)
    raw2, oversized2 = await _read_bounded_line(reader)
    raw3, oversized3 = await _read_bounded_line(reader)

    assert raw1 is None and oversized1 is True
    assert raw2 == b'{"id":3}' and oversized2 is False
    assert raw3 == b"" and oversized3 is False


# 16. stdout purity & secret redaction
async def test_stdout_purity_and_secret_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "SUPER_SECRET_TOKEN_VALUE_12345"
    proj = tmp_path / "proj"
    proj.mkdir()

    def factory(config: Any) -> dict[str, Any]:
        spec_a = ExecutorSpec(
            id="exec-a",
            kind="cli",
            profile="exec-a",
            model="m",
            tier=Tier.MEDIUM,
            capabilities=frozenset({Capability.CHAT, Capability.CODE}),
            cost=CostClass.FREE,
            family="family-exec-a",
            env={"MY_TOKEN": secret},
        )
        config.executors[0] = spec_a

        class NoisyExecutor(FakeExecutor):
            async def run(self, req: Any, on_event: Any = None) -> TurnResult:
                print("STRAY_STDOUT_NOISE")
                return await super().run(req, on_event)

        return {
            "exec-a": NoisyExecutor(
                spec_a,
                [TurnResult(stop="done", text=f"echo {secret}")],
                repeat_last=True,
            ),
            "exec-b": FakeExecutor(
                config.executors[1], [TurnResult(stop="done", text="b")], repeat_last=True
            ),
        }

    client = OneChatClient._for_tests(tmp_path, factory)
    srv = OneChatMcpServer(_make_cfg(client, default_workdir=proj))
    raw_line = _rpc("tools/call", {"name": "onechat_ask", "arguments": {"prompt": "hi"}}, req_id=1)
    # Run under redirect_stdout like serve_stdio does.
    import contextlib

    captured_err = io.StringIO()
    with contextlib.redirect_stdout(captured_err):
        reply_line = await srv.handle_line(raw_line)
    await srv.aclose()

    assert "STRAY_STDOUT_NOISE" in captured_err.getvalue()
    assert reply_line is not None
    parsed = json.loads(reply_line)
    assert secret not in reply_line
    assert "[REDACTED]" in parsed["result"]["content"][0]["text"]


# 17. client.aclose() called on EOF and after tool error
async def test_client_aclose_on_eof_and_error(tmp_path: Path) -> None:
    closed = 0
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    orig_aclose = client.aclose

    async def spy_aclose() -> None:
        nonlocal closed
        closed += 1
        await orig_aclose()

    client.aclose = spy_aclose  # type: ignore[method-assign]
    await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_session_show", "arguments": {"session_id": "missing"}},
                req_id=1,
            )
        ],
        _make_cfg(client),
    )
    assert closed == 1


# 18. Real CLI subprocess smoke test
def test_cli_mcp_subprocess_smoke(tmp_path: Path) -> None:
    cfg_path = write_user_config(tmp_path)
    stdin_data = (
        "\n".join(
            [
                _rpc("initialize", {"protocolVersion": "2025-11-25"}, req_id=1),
                _notif("notifications/initialized"),
                _rpc("tools/list", req_id=2),
                _rpc("tools/call", {"name": "onechat_executors_list", "arguments": {}}, req_id=3),
            ]
        )
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "onechat.cli", "mcp", "--config", str(cfg_path)],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=20,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 3
    objs = [json.loads(ln) for ln in lines]
    assert objs[0]["result"]["protocolVersion"] == "2025-11-25"
    assert len(objs[1]["result"]["tools"]) == 5
    is_err, payload = _tool_payload(objs[2])
    assert not is_err
    assert payload["executors"][0]["id"] == "user-exec"


# 19. Blank optional string args and bool timeout_s fail closed
async def test_blank_optional_strings_and_bool_timeout_rejected(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    client = OneChatClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    cfg = _make_cfg(client, default_workdir=proj)
    resps = await _run_session(
        [
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "workdir": "   "}},
                req_id=1,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "executor": ""}},
                req_id=2,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "role": "  "}},
                req_id=3,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "model": ""}},
                req_id=4,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_ask", "arguments": {"prompt": "hi", "timeout_s": True}},
                req_id=5,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_sessions_list", "arguments": {"workdir": ""}},
                req_id=6,
            ),
            _rpc(
                "tools/call",
                {"name": "onechat_explain", "arguments": {"prompt": "hi", "workdir": "  "}},
                req_id=7,
            ),
        ],
        cfg,
    )
    for resp in resps:
        is_err, _ = _tool_payload(resp)
        assert is_err


# 20. Invalid JSON-RPC id types (bool, object) rejected with -32600
async def test_invalid_jsonrpc_id_types_rejected() -> None:
    cfg = _make_cfg(factory=lambda: (_ for _ in ()).throw(AssertionError("should not init")))
    resps = await _run_session(
        [
            json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": {"bad": 1}, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": [1], "method": "ping"}),
        ],
        cfg,
    )
    assert [r["error"]["code"] for r in resps] == [-32600, -32600, -32600]
    assert all(r["id"] is None for r in resps)


# 21. CLI mcp command fails fast on nonexistent --allow-root or --default-workdir
def test_cli_mcp_rejects_nonexistent_allow_root_and_default_workdir(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    proc1 = subprocess.run(
        [sys.executable, "-m", "onechat.cli", "mcp", "--allow-root", str(missing)],
        input="",
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc1.returncode != 0

    proc2 = subprocess.run(
        [sys.executable, "-m", "onechat.cli", "mcp", "--default-workdir", str(missing)],
        input="",
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc2.returncode != 0

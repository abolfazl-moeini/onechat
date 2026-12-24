"""Regression tests for the security/compliance review findings."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from onechat.config import CliProfile
from onechat.contracts import Capability, CostClass, Event, ExecutorSpec, Tier
from onechat.executors.cli import CliExecutor, _child_env, unsafe_auto_allowed
from onechat.executors.parser_cc import CCFamily
from onechat.executors.parser_tool_streams import CodexFamily, OpencodeFamily
from onechat.executors.process import AsyncProcessRunner
from onechat.gitstate import _git_cmd, _git_env, async_git_state, git_state
from onechat.sdk import OneChatClient
from onechat.store import LeaseLost, Store


def _cli_spec(env: dict[str, str] | None = None) -> ExecutorSpec:
    return ExecutorSpec(
        id="redact-test",
        kind="cli",
        profile="plain",
        model="m",
        tier=Tier.MEDIUM,
        capabilities=frozenset({Capability.CHAT}),
        cost=CostClass.FREE,
        family="test",
        env=env or {},
    )


def test_git_state_blocks_repository_fsmonitor_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    marker = tmp_path / "pwned"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=repo, check=True)

    git_state(repo)
    assert not marker.exists()
    assert "core.fsmonitor=false" in _git_cmd("status")
    assert "GIT_DIR" not in _git_env()


@pytest.mark.asyncio
async def test_async_git_state_blocks_repository_fsmonitor_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    marker = tmp_path / "pwned"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=repo, check=True)

    await async_git_state(repo)
    assert not marker.exists()


def test_store_creates_private_directory_and_database(tmp_path: Path) -> None:
    db = tmp_path / "private" / "onechat.db"
    Store(db).close()
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(db.parent).st_mode) == 0o700


def test_tool_events_are_redacted_before_callbacks() -> None:
    secret = "arbitrary-secret-value"
    executor = CliExecutor(
        _cli_spec(env={"CUSTOM_SECRET": secret}),
        CliProfile(
            name="plain", binary="true", new=["{prompt}"], resume=["{prompt}"], parser="plain"
        ),
    )

    class FakeStream:
        def feed(self, _line: str) -> list[Event]:
            return [Event(kind="tool", text=f"tool: curl {secret}")]

    events: list[Event] = []
    executor._line_sink(FakeStream(), events.append)("ignored")
    assert events and secret not in events[0].text
    assert "[REDACTED]" in events[0].text


def test_capture_sanitizes_env_values_and_rejects_path_escape(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "capture_cli", Path(__file__).resolve().parent.parent / "scripts" / "capture_cli.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    result = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="secret-value\n", stderr="secret-value\n"
    )
    meta = module.write_fixtures(
        tmp_path,
        "profile",
        "case",
        ["echo", "secret-value"],
        result,
        1.0,
        "/home/user",
        {"CUSTOM_SECRET": "secret-value"},
    )
    assert meta["env_keys"] == ["CUSTOM_SECRET"]
    persisted = (tmp_path / "profile" / "case.meta.json").read_text(encoding="utf-8")
    assert "secret-value" not in persisted

    with pytest.raises(ValueError, match="profile"):
        module.write_fixtures(
            tmp_path, "../escape", "case", ["echo"], result, 1.0, "/home/user", {}
        )


def test_codex_warnings_do_not_poison_completed_turn() -> None:
    lines = [
        '{"type":"item.completed","item":{"type":"error","details":{"type":"error","message":"deprecated"}}}',
        '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}',
    ]
    parser = CodexFamily()
    for line in lines:
        parser.feed(line)
    parsed = parser.finalize()
    assert parsed.text == "ok"
    assert parsed.error is None


def test_opencode_tool_only_turn_is_success_but_retry_is_not_suppressed() -> None:
    tool = '{"type":"tool","sessionID":"s","part":{"tool":"bash","title":"ls"}}'
    retry = '{"type":"retry","sessionID":"s","error":"rate limit 429"}'

    parser = OpencodeFamily()
    parser.feed(tool)
    parsed = parser.finalize()
    assert parsed.error is None

    parser2 = OpencodeFamily()
    parser2.feed(tool)
    parser2.feed(retry)
    parsed2 = parser2.finalize()
    assert parsed2.error == "rate limit 429"


def test_gemini_native_error_status_is_authoritative() -> None:
    parser = CCFamily()
    parser.feed('{"type":"message","status":"error","error":{"message":"quota exhausted"}}')
    parsed = parser.finalize()
    assert parsed.error == "quota exhausted"


def test_process_runner_fails_fast_and_terminates_on_parser_error(tmp_path: Path) -> None:
    runner = AsyncProcessRunner()

    def boom(_line: str) -> None:
        raise RuntimeError("parser boom")

    start = time.monotonic()
    with pytest.raises(RuntimeError, match="parser boom"):
        asyncio.run(
            runner.run(
                ["sh", "-c", "echo hi; sleep 30"],
                tmp_path,
                None,
                None,
                30,
                boom,
            )
        )
    assert time.monotonic() - start < 5


def test_sdk_rejects_reusing_session_with_a_different_workdir(tmp_path: Path) -> None:
    client = OneChatClient._for_tests(tmp_path, lambda _cfg: {})
    try:
        client.session(workdir=tmp_path / "a", session_id="same")
        with pytest.raises(ValueError, match="bound to workdir"):
            client.session(workdir=tmp_path / "b", session_id="same")
    finally:
        client.close()


def test_lease_fencing_blocks_stale_owner_writes(tmp_path: Path) -> None:
    store = Store(tmp_path / "fence.db")
    try:
        store.create_session("s", "t", str(tmp_path))
        assert store.acquire_lease("s", "owner-a", 10_000.0, 0.0)
        store.append_turn("s", 0, "user", "hi", "", "done", owner="owner-a")
        with pytest.raises(LeaseLost):
            store.append_turn("s", 1, "user", "stale", "", "done", owner="owner-b")
        with pytest.raises(LeaseLost):
            store.set_summary("s", "stale", 0, owner="owner-b")
        with pytest.raises(LeaseLost):
            store.set_native("s", "e", "n", 0, owner="owner-b")
    finally:
        store.close()


def test_delete_session_refuses_an_active_lease(tmp_path: Path) -> None:
    import time

    store = Store(tmp_path / "lease.db")
    try:
        store.create_session("s", "t", str(tmp_path))
        now = time.time()
        assert store.acquire_lease("s", "owner-a", now + 100, now)
        with pytest.raises(LeaseLost):
            store.delete_session("s")
        store.delete_session("s", force=True)
        assert store.get_session("s") is None
    finally:
        store.close()


def test_lease_renewal_cannot_reclaim_a_released_foreign_lease(tmp_path: Path) -> None:
    store = Store(tmp_path / "renew.db")
    try:
        store.create_session("s", "t", str(tmp_path))
        assert store.acquire_lease("s", "owner-a", 10.0, 0.0)
        assert store.acquire_lease("s", "owner-b", 20.0, 11.0)  # expired -> new owner
        store.release_lease("s", "owner-b")
        assert not store.renew_lease("s", "owner-a", 30.0)  # stale worker must stop
    finally:
        store.close()


def test_unsafe_profile_flags_require_opt_in(monkeypatch) -> None:
    profile = CliProfile(
        name="claude",
        binary="claude",
        new=["-p", "{prompt}", "{auto}"],
        resume=["-p", "{prompt}", "{auto}"],
        auto=[],
        unsafe_auto=["--permission-mode", "bypassPermissions"],
        parser="claude_stream_json",
    )
    spec = _cli_spec()
    from onechat.contracts import TurnRequest

    req = TurnRequest(prompt="hello", workdir=Path("."))
    from onechat.executors.cli import build_argv

    assert "--permission-mode" not in build_argv(profile, spec, req)[0]
    monkeypatch.setenv("ONECHAT_ALLOW_UNSAFE", "1")
    assert unsafe_auto_allowed()
    assert "--permission-mode" in build_argv(profile, spec, req)[0]


def test_child_env_minimal_by_default_and_opt_in(monkeypatch) -> None:
    monkeypatch.setenv("UNRELATED_SECRET", "top-secret-value")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    spec = _cli_spec(env={"CODEX_HOME": "/tmp/acc"})
    env = _child_env(spec)
    assert env["PATH"] == "/usr/bin"
    assert env["CODEX_HOME"] == "/tmp/acc"
    assert "UNRELATED_SECRET" not in env
    assert "SSH_AUTH_SOCK" not in env  # H-23: the agent is a credential channel

    inherited = spec.model_copy(update={"inherit_env": True})
    assert _child_env(inherited)["UNRELATED_SECRET"] == "top-secret-value"
    assert _child_env(inherited)["SSH_AUTH_SOCK"] == "/tmp/agent.sock"


def test_git_state_ignores_parent_repo_from_subdir(tmp_path: Path) -> None:
    repo = tmp_path / "parent"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    sub = repo / "sub"
    sub.mkdir()
    (sub / "file.txt").write_text("untracked")
    assert git_state(sub) == ""
    assert asyncio.run(async_git_state(sub)) == ""

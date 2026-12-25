"""Plan 02 CliExecutor tests: argv building, env merge, classification, event streaming."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from router_fakes import FakeProcessRunner

from onechat.config import CliProfile
from onechat.contracts import Capability, CostClass, ExecutorSpec, Stop, Tier
from onechat.executors.cli import CliExecutor

CODEX = CliProfile(
    name="codex",
    binary="codex",
    new=["exec", "--json", "-m", "{model}", "{auto}", "{prompt}"],
    resume=["exec", "resume", "{session_id}", "--json", "-m", "{model}", "{auto}", "{prompt}"],
    auto=["--sandbox", "workspace-write"],
    prompt_via="argv",
    parser="codex_jsonl",
    quota_patterns=["usage limit", "429"],
    auth_patterns=["not logged in", "401"],
)
STDIN_PROFILE = CliProfile(
    name="stdincli",
    binary="stdincli",
    new=["run", "--model", "{model}"],
    resume=["run", "--model", "{model}"],
    auto=["--yolo"],
    prompt_via="stdin",
    parser="codex_jsonl",
    quota_patterns=[],
    auth_patterns=[],
)


def spec(**kw) -> ExecutorSpec:
    base = dict(
        id="codex-main",
        kind="cli",
        profile="codex",
        model="gpt-5-codex",
        tier=Tier.MEDIUM,
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        cost=CostClass.SUBSCRIPTION,
        family="openai",
    )
    base.update(kw)
    return ExecutorSpec(**base)


def executor(
    runner: FakeProcessRunner, sp: ExecutorSpec | None = None, profile: CliProfile = CODEX
) -> CliExecutor:
    return CliExecutor(sp or spec(), profile, runner=runner, which=lambda _: True)


def test_available_requires_binary_on_path() -> None:
    exe = CliExecutor(spec(), CODEX, runner=FakeProcessRunner(), which=lambda _: None)
    assert exe.available() is False


def test_builds_new_argv() -> None:
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    req = _req()
    import asyncio

    asyncio.run(executor(runner).run(req))
    argv = runner.calls[0]["argv"]
    assert argv[0] == "codex"  # binary prepended by run()
    assert argv[1:3] == ["exec", "--json"]
    assert "gpt-5-codex" in argv and "Reply with the word PONG" in argv
    assert "--sandbox" in argv and "workspace-write" in argv


def _req(**kw):
    from onechat.contracts import TurnRequest

    base = dict(prompt="Reply with the word PONG", workdir=Path("/tmp"))
    base.update(kw)
    return TurnRequest(**base)


def test_builds_resume_argv() -> None:
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    import asyncio

    asyncio.run(executor(runner).run(_req(native_session_id="thr-7")))
    argv = runner.calls[0]["argv"]
    assert "resume" in argv and "thr-7" in argv


def test_prompt_via_stdin() -> None:
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    import asyncio

    asyncio.run(executor(runner, spec(profile="stdincli"), STDIN_PROFILE).run(_req()))
    call = runner.calls[0]
    assert "Reply with the word PONG" not in call["argv"]
    assert call["stdin"] == "Reply with the word PONG"


def test_auto_flags_expanded() -> None:
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    import asyncio

    asyncio.run(executor(runner).run(_req()))
    argv = runner.calls[0]["argv"]
    assert "--sandbox" in argv and "workspace-write" in argv and "{auto}" not in argv


def test_env_merged_with_account_dir() -> None:
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    sp = spec(env={"CODEX_HOME": "/tmp/acc2"})
    import asyncio

    asyncio.run(executor(runner, sp).run(_req()))
    assert runner.calls[0]["env"]["CODEX_HOME"] == "/tmp/acc2"
    assert "PATH" in runner.calls[0]["env"]  # os.environ merged in


def test_quota_classified_with_retry_after() -> None:
    runner = FakeProcessRunner(
        lines=[json.dumps({"type": "error", "message": "usage limit reached, try again in 5m"})],
        exit_code=1,
    )
    import asyncio

    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.QUOTA
    assert result.retry_after_s == 300


def test_auth_classified() -> None:
    runner = FakeProcessRunner(
        lines=[json.dumps({"type": "error", "message": "401 forbidden"})], exit_code=1
    )
    import asyncio

    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.AUTH


def test_timeout_classified() -> None:
    runner = FakeProcessRunner(lines=[], exit_code=0, timeout=True)
    import asyncio

    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.TIMEOUT


def test_empty_text_is_error() -> None:
    runner = FakeProcessRunner(lines=[], exit_code=0)
    import asyncio

    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.ERROR


def test_success_is_done() -> None:
    runner = FakeProcessRunner(
        lines=[
            json.dumps({"type": "thread.started", "thread_id": "thr-1"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "i", "type": "agent_message", "text": "PONG"},
                }
            ),
            json.dumps(
                {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}
            ),
        ],
        exit_code=0,
    )
    import asyncio

    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.DONE
    assert result.text == "PONG"
    assert result.native_session_id == "thr-1"
    assert result.usage.output_tokens == 1


def test_events_streamed_from_fixture() -> None:
    """Replay the real claude fixture (assistant text present); events stream incrementally."""
    profile = CliProfile(
        name="claude",
        binary="claude",
        new=["x", "{prompt}"],
        resume=["x", "{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="claude_stream_json",
        quota_patterns=[],
        auth_patterns=["Failed to authenticate", "authentication_failed"],
    )
    runner = FakeProcessRunner.from_fixture("claude", "new_turn")
    seen: list[str] = []
    import asyncio

    result = asyncio.run(
        executor(runner, spec(id="claude-x"), profile).run(
            _req(), on_event=lambda e: seen.append(e.kind)
        )
    )
    assert result.stop == Stop.AUTH
    assert "text" in seen


def test_effort_flags_match_binary_name_and_respect_template_override() -> None:
    """_effort_flags matches binary basename, and build_argv checks template."""
    from onechat.contracts import Capability, CostClass, ExecutorSpec, Tier, TurnRequest
    from onechat.executors.cli import _effort_flags, build_argv

    prof_acc2 = CliProfile(
        name="codex-work",
        binary="/usr/local/bin/codex",
        new=["codex", "{auto}", "-p", "{prompt}"],
        resume=["codex", "{auto}", "resume", "{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="codex_json",
        quota_patterns=[],
        auth_patterns=[],
    )
    assert _effort_flags(prof_acc2, "hello") == ["-c", 'model_reasoning_effort="medium"']
    assert _effort_flags(prof_acc2, "run deepswe benchmark") == [
        "-c",
        'model_reasoning_effort="high"',
    ]

    # Template already has effort override
    prof_custom = CliProfile(
        name="codex-work",
        binary="codex",
        new=["codex", "{auto}", "-c", 'model_reasoning_effort="low"', "-p", "{prompt}"],
        resume=["codex", "{auto}", "resume", "{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="codex_json",
        quota_patterns=[],
        auth_patterns=[],
    )
    spec = ExecutorSpec(
        id="c1",
        kind="cli",
        profile="codex-work",
        family="codex",
        model="m",
        tier=Tier.MEDIUM,
        capabilities=frozenset({Capability.CHAT}),
        cost=CostClass.FREE,
    )
    req = TurnRequest(prompt="hello", session_id="s1", workdir=Path("/tmp"))
    argv, _ = build_argv(prof_custom, spec, req)
    # Must NOT have injected duplicate medium effort flag
    assert argv.count("-c") == 1
    assert 'model_reasoning_effort="low"' in argv
    assert 'model_reasoning_effort="medium"' not in argv


PACKAGED_PROFILE_DIR = Path(__file__).resolve().parent.parent / "src" / "onechat" / "profiles"


@pytest.mark.parametrize(
    "profile_name, expected",
    [
        ("claude", Stop.AUTH),  # "Failed to authenticate: OAuth session expired"
        ("opencode", Stop.AUTH),  # "Access denied by security policy"
        ("agy", Stop.AUTH),  # "Eligibility check failed ... /login"
        ("qwen", Stop.AUTH),  # "No auth type is selected"
        ("codex", Stop.ERROR),  # 403 country block is not an auth/quota marker
    ],
)
def test_cli_fixture_classification_per_profile(profile_name: str, expected: Stop) -> None:
    """M-44: each captured error stream must classify to its REAL stop, not 'any of three'."""
    import yaml

    raw = (PACKAGED_PROFILE_DIR / f"{profile_name}.yaml").read_text(encoding="utf-8")
    profile = CliProfile(**yaml.safe_load(raw))
    runner = FakeProcessRunner.from_fixture(profile_name, "new_turn")
    result = asyncio.run(executor(runner, spec(id=f"{profile_name}-x"), profile).run(_req()))

    assert result.stop is expected
    assert result.error  # every captured failure carries an explanation


def test_from_fixture_replays_captured_stderr() -> None:
    """M-42: captured stderr must reach the classifier instead of being dropped."""
    runner = FakeProcessRunner.from_fixture("agy", "new_turn")
    assert "Eligibility check failed" in runner.stderr_tail


def test_process_runner_inactivity_timeout_kills_silent_child(tmp_path: Path) -> None:
    """AsyncProcessRunner aborts a subprocess that emits 0 bytes within inactivity_timeout_s."""
    import asyncio
    import sys

    from onechat.executors.process import AsyncProcessRunner

    runner = AsyncProcessRunner()

    # Script that sleeps silently without producing any stdout
    argv = [sys.executable, "-c", "import time; time.sleep(10)"]
    lines: list[str] = []
    res = asyncio.run(
        runner.run(
            argv,
            cwd=tmp_path,
            env=None,
            stdin=None,
            timeout_s=10,
            on_line=lines.append,
            inactivity_timeout_s=1,
        )
    )
    assert res.timed_out is True
    assert "inactivity" in res.stderr_tail.lower() or res.exit_code != 0


def test_process_runner_inactivity_timeout_resets_on_output(tmp_path: Path) -> None:
    """AsyncProcessRunner resets inactivity timer each time stdout or stderr is produced."""
    import asyncio
    import sys

    from onechat.executors.process import AsyncProcessRunner

    runner = AsyncProcessRunner()

    # Script produces output every 0.3s for 3 iterations (total ~0.9s > 0.5s inactivity timeout)
    script = (
        "import time, sys\n"
        "for i in range(3):\n"
        "    time.sleep(0.3)\n"
        "    print(f'tick {i}', flush=True)\n"
    )
    argv = [sys.executable, "-c", script]
    lines: list[str] = []
    res = asyncio.run(
        runner.run(
            argv,
            cwd=tmp_path,
            env=None,
            stdin=None,
            timeout_s=5,
            on_line=lines.append,
            inactivity_timeout_s=1,
        )
    )
    assert res.timed_out is False
    assert len(lines) == 3
    assert res.exit_code == 0


# ---- T05: real AsyncProcessRunner streaming contracts (local processes, no network) ----


async def test_handles_stdout_line_over_64kib(tmp_path: Path) -> None:
    """T05: chunked reads — one >64 KiB JSON line must arrive whole (no ValueError/deadlock)."""

    from onechat.executors.process import AsyncProcessRunner

    runner = AsyncProcessRunner()
    result = await runner.run(
        ["python3", "-c", 'import json; print(json.dumps({"x": "a" * 100000}))'],
        cwd=tmp_path,
        env=None,
        stdin=None,
        timeout_s=30,
        on_line=lambda _line: None,
    )
    assert result.exit_code == 0, result.stderr_tail
    assert len(result.stdout_lines) == 1
    assert json.loads(result.stdout_lines[0])["x"] == "a" * 100000


async def test_stdin_write_within_timeout_and_broken_pipe_safe(tmp_path: Path) -> None:
    """T05: child exits before reading stdin — feed must fail soft, exit code carried."""

    from onechat.executors.process import AsyncProcessRunner

    runner = AsyncProcessRunner()
    result = await runner.run(
        ["python3", "-c", "import sys; sys.exit(1)"],
        cwd=tmp_path,
        env=None,
        stdin="x" * 200_000,
        timeout_s=30,
        on_line=lambda _line: None,
    )
    assert result.exit_code == 1


async def test_cancelled_error_terminates_child_group(tmp_path: Path) -> None:
    """T05: cancelling run() must kill the whole process group (bash trap proves it)."""
    import asyncio
    import time as _time

    from onechat.executors.process import AsyncProcessRunner

    marker = tmp_path / "alive"
    script = f"trap 'rm -f {marker}' TERM; touch {marker}; sleep 30"
    runner = AsyncProcessRunner()
    task = asyncio.create_task(
        runner.run(
            ["bash", "-c", script],
            cwd=tmp_path,
            env=None,
            stdin=None,
            timeout_s=60,
            on_line=lambda _line: None,
        )
    )
    await asyncio.sleep(0.5)
    assert marker.exists()  # child started
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    deadline = _time.monotonic() + 6.0  # SIGTERM grace (5s) + SIGKILL slack
    while _time.monotonic() < deadline and marker.exists():
        await asyncio.sleep(0.1)
    assert not marker.exists(), "child group survived cancellation"


# ---- T07: classification order, boundary safety, linear sink, argv hardening ----------


def test_succeeded_turn_with_401_in_stderr_not_classified_as_auth() -> None:
    """T07: exit 0 + parsed text + no parsed.error => DONE even if stderr mentions 401."""
    runner = FakeProcessRunner(
        lines=[
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "i", "type": "agent_message", "text": "OK"},
                }
            )
        ],
        exit_code=0,
        stderr_tail="server on port 4010, login ok",
    )
    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.DONE
    assert result.text == "OK"


def test_tool_only_declined_codex_turn_is_done() -> None:
    """T07: a declined-only codex turn (tool event, no text) is a healthy DONE."""
    runner = FakeProcessRunner(
        lines=[
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "i1",
                        "type": "command_execution",
                        "command": "rm -rf /",
                        "status": "declined",
                    },
                }
            )
        ],
        exit_code=0,
    )
    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.DONE


def test_parse_exception_converted_to_error_value() -> None:
    """T07: any exception while parsing/classifying becomes Stop.ERROR (Rule 8)."""
    broken = CliProfile(
        name="broken",
        binary="broken",
        new=["{prompt}"],
        resume=["{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="no_such_parser",
        quota_patterns=[],
        auth_patterns=[],
    )
    runner = FakeProcessRunner(lines=["whatever"], exit_code=0)
    result = asyncio.run(CliExecutor(spec(id="broken-x"), broken, runner=runner).run(_req()))
    assert result.stop == Stop.ERROR
    assert result.error  # honest detail, redacted


def test_build_argv_no_placeholder_cascade(monkeypatch) -> None:
    """T07: single-pass expansion — a {model} value containing '{prompt}' stays data."""
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    sp = spec(model="gpt-{prompt}-x")
    asyncio.run(executor(runner, sp).run(_req(prompt="hello")))
    argv = runner.calls[0]["argv"]
    assert "gpt-{prompt}-x" in argv  # single pass: no cascaded re-expansion
    assert "gpt-hello-x" not in argv


def test_build_argv_prompt_starting_with_dash_gets_separator() -> None:
    """T07: a prompt that looks like a flag cannot be parsed as one (insert '--')."""
    runner = FakeProcessRunner(lines=["not json"], exit_code=1)
    plain = CliProfile(
        name="plain",
        binary="plain",
        new=["run", "{prompt}"],
        resume=["run", "{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="codex_jsonl",
        quota_patterns=[],
        auth_patterns=[],
    )
    asyncio.run(executor(runner, spec(id="plain-x"), plain).run(_req(prompt="-Weird")))
    argv = runner.calls[0]["argv"]
    assert "--" in argv and argv.index("--") == argv.index("-Weird") - 1


def test_line_sink_is_linear(monkeypatch) -> None:
    """T07: N lines feed the parser N times — never O(N^2) re-parsing of the whole stream."""
    import onechat.executors.cli as cli_mod
    import onechat.executors.parsers as parsers_mod
    from onechat.executors.parsers import StreamParser as RealStreamParser

    total_lines = {"n": 0}
    real_parse = parsers_mod.parse

    def counting_parse(name, lines):
        total_lines["n"] += len(lines)
        return real_parse(name, lines)

    class CountingSP(RealStreamParser):
        def feed(self, line):
            total_lines["n"] += 1
            return super().feed(line)

    monkeypatch.setattr(cli_mod, "parse", counting_parse, raising=False)
    monkeypatch.setattr(cli_mod, "StreamParser", CountingSP, raising=False)
    lines = [json.dumps({"type": "agent_message", "text": f"m{i}"}) for i in range(1000)]
    runner = FakeProcessRunner(lines=lines, exit_code=0)
    asyncio.run(executor(runner).run(_req()))
    assert total_lines["n"] == 1000


def test_timeout_redacts_env_secret_and_omits_none_string(monkeypatch) -> None:
    """Audit: timeout error uses self._redact (masks spec.env) and never stringifies 'None'."""
    from onechat.executors.process import ProcResult

    class TimeoutRunner:
        async def run(self, argv, cwd, env, stdin, timeout_s, on_line):
            return ProcResult(
                exit_code=-1,
                stdout_lines=[],
                stderr_tail="leaked supersecretvalue123",
                timed_out=True,
                duration_s=1.0,
            )

    sp = spec(env={"MY_SECRET_KEY": "supersecretvalue123"})
    monkeypatch.setenv("MY_SECRET_KEY", "supersecretvalue123")
    res = asyncio.run(executor(TimeoutRunner(), sp).run(_req()))
    assert res.stop == Stop.TIMEOUT
    assert "supersecretvalue123" not in (res.error or "")
    assert not (res.error or "").startswith("None")


def test_terminate_group_ignores_process_lookup_error() -> None:
    """Audit: _terminate_group must not raise ProcessLookupError if child already exited."""
    from onechat.executors.process import AsyncProcessRunner

    class DeadProc:
        pid = 999999999

        def terminate(self) -> None:
            raise ProcessLookupError

        def kill(self) -> None:
            raise ProcessLookupError

        async def wait(self) -> int:
            return 0

    asyncio.run(AsyncProcessRunner()._terminate_group(DeadProc()))  # type: ignore[arg-type]


def test_cli_executor_redacts_spec_env_without_os_environ() -> None:
    """Bug 1: spec.env secret values must be masked even when NOT set in os.environ."""
    secret = "inline-secret-value-999"
    runner = FakeProcessRunner(lines=[], stderr_tail=f"auth failed: {secret}", exit_code=1)
    sp = spec(env={"CUSTOM_TOKEN": secret})
    res = asyncio.run(executor(runner, sp).run(_req()))
    assert res.stop == Stop.ERROR
    assert secret not in (res.error or "")


def test_cli_executor_isolates_on_event_exception() -> None:
    """Bug 2: callback errors in on_event must not abort stdout pumping or fail the turn."""
    lines = [
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}})
    ]
    runner = FakeProcessRunner(lines=lines, exit_code=0)

    def boom(_ev) -> None:
        raise RuntimeError("ui crash")

    res = asyncio.run(executor(runner).run(_req(), on_event=boom))
    assert res.stop == Stop.DONE
    assert res.text == "hello"


def test_build_argv_prompt_as_option_value_gets_no_separator() -> None:
    """M-50: `--prompt {prompt}` takes the prompt as a VALUE — '--' would corrupt it."""
    from onechat.executors.cli import build_argv

    prof = CliProfile(
        name="optprompt",
        binary="optprompt",
        new=["run", "--prompt", "{prompt}"],
        resume=["run", "--prompt", "{prompt}", "--session", "{session_id}"],
        auto=[],
        prompt_via="argv",
        parser="codex_jsonl",
    )
    argv, _ = build_argv(prof, spec(id="opt-x"), _req(prompt="--verbose do it"))
    assert argv == ["run", "--prompt", "--verbose do it"]
    assert "--" not in argv


@pytest.mark.parametrize(
    "template, expected",
    [
        (["run", "{prompt}"], True),  # subcommand then positional
        (["-p", "{prompt}"], False),  # short option value
        (["run", "--prompt", "{prompt}"], False),  # long option value
        (["exec", "-m", "{model}", "{auto}", "{prompt}"], True),  # placeholder = value
        (["run", "{auto}", "{prompt}"], True),  # {auto} may expand to nothing
        (["run", "{prompt}", "--json"], True),  # options after the prompt
    ],
)
def test_prompt_slot_positional_inference(template: list[str], expected: bool) -> None:
    """M-50: positional-ness is a property of the template, not of the built argv."""
    from onechat.executors.cli import _prompt_slot_is_positional

    assert _prompt_slot_is_positional(template) is expected


def test_packaged_profiles_never_read_benign_prose_as_auth() -> None:
    """M-52: bare substring markers must not cost a healthy backend a 24h cooldown."""
    import yaml

    benign = "unknown author; see the login flow docs and authentication notes"
    profile_dir = Path(__file__).resolve().parent.parent / "src" / "onechat" / "profiles"
    for path in sorted(profile_dir.glob("*.yaml")):
        profile = CliProfile(**yaml.safe_load(path.read_text(encoding="utf-8")))
        runner = FakeProcessRunner(lines=[""], exit_code=1, stderr_tail=benign)
        result = asyncio.run(executor(runner, spec(id=f"{profile.name}-x"), profile).run(_req()))
        assert result.stop is Stop.ERROR, f"{profile.name}: {result.stop} from benign prose"


def test_build_argv_large_non_flag_prompt_no_spurious_double_dash() -> None:
    """Bug 2: large prompts not starting with '-' must NOT get a spurious '--'."""
    from onechat.executors.cli import build_argv

    plain = CliProfile(
        name="plain",
        binary="plain",
        new=["run", "{prompt}"],
        resume=["run", "{prompt}"],
        auto=[],
        prompt_via="argv",
        parser="codex_jsonl",
        quota_patterns=[],
        auth_patterns=[],
    )
    argv, _ = build_argv(plain, spec(id="plain-x"), _req(prompt="x" * 40000))
    assert "--" not in argv


def test_universal_quota_and_unavailable_patterns() -> None:
    profile = CliProfile(
        name="testcli",
        binary="testcli",
        new=["run"],
        resume=["resume"],
        parser="codex_jsonl",
        quota_patterns=[],
        auth_patterns=[],
        unavailable_patterns=["connection refused"],
    )
    # Number "4290" is not status 429
    runner = FakeProcessRunner(lines=[], exit_code=1, stderr_tail="process pid 4290 terminated")
    res = asyncio.run(executor(runner, profile=profile).run(_req()))
    assert res.stop == Stop.ERROR

    # "limit reached" triggers Stop.QUOTA
    runner_quota = FakeProcessRunner(
        lines=[], exit_code=1, stderr_tail="error: limit reached, wait 10s"
    )
    res_quota = asyncio.run(executor(runner_quota, profile=profile).run(_req()))
    assert res_quota.stop == Stop.QUOTA

    # "HTTP 429" triggers Stop.QUOTA
    runner_429 = FakeProcessRunner(lines=[], exit_code=1, stderr_tail="HTTP 429 Too Many Requests")
    res_429 = asyncio.run(executor(runner_429, profile=profile).run(_req()))
    assert res_429.stop == Stop.QUOTA


def test_cli_effort_flags() -> None:
    from onechat.executors.cli import _effort_flags

    assert _effort_flags(CODEX, "Write a quick script") == [
        "-c",
        'model_reasoning_effort="medium"',
    ]
    assert _effort_flags(CODEX, "Solve DeepSWE issue 402") == [
        "-c",
        'model_reasoning_effort="high"',
    ]
    assert _effort_flags(CODEX, "AutomationBench browser agent test") == [
        "-c",
        'model_reasoning_effort="high"',
    ]


def test_spec_reasoning_effort_overrides_default_and_opencode_variant() -> None:
    from onechat.config import CliProfile
    from onechat.executors.cli import build_argv

    codex_spec = spec(id="codex-high", profile="codex", model="gpt-6-luna", reasoning_effort="high")
    argv_codex, _ = build_argv(CODEX, codex_spec, _req(prompt="Write a quick script"))
    assert 'model_reasoning_effort="high"' in argv_codex
    assert 'model_reasoning_effort="medium"' not in argv_codex

    opencode_prof = CliProfile(
        name="opencode",
        binary="opencode",
        new=["run", "{prompt}", "--format", "json", "-m", "{model}", "{auto}"],
        resume=["run", "{prompt}", "--session", "{session_id}", "-m", "{model}", "{auto}"],
        auto=[],
        parser="opencode_json",
    )
    oc_spec = spec(
        id="oc-muse",
        profile="opencode",
        model="opencode-go/muse-spark-1.3-contributor",
        reasoning_effort="xhigh",
    )
    argv_oc, _ = build_argv(opencode_prof, oc_spec, _req(prompt="hello"))
    assert "opencode-go/muse-spark-1.3-contributor#xhigh" in argv_oc

    oc_already = spec(
        id="oc-already",
        profile="opencode",
        model="opencode-go/deepseek-v4.1-flash#max",
        reasoning_effort="high",
    )
    argv_oc2, _ = build_argv(opencode_prof, oc_already, _req(prompt="hello"))
    assert "opencode-go/deepseek-v4.1-flash#max" in argv_oc2


# ---- A3 / ONECHAT-01: failure-mode contract at the executor boundary ---------------

_SECRET = "sk-TESTSECRET1234567890abcdef"  # secret-shaped sentinel for SECRET_RE


def _done_lines(text: str) -> list[str]:
    return [
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]


def test_runner_timeout_error_is_timeout_stop_and_bounded() -> None:
    """A3: a runner deadline (TimeoutError at the boundary) maps to Stop.TIMEOUT."""

    class TimeoutRunner:
        supports_inactivity_timeout = True

        def __init__(self) -> None:
            self.timeout_s: int | None = None

        async def run(self, argv, cwd, env, stdin, timeout_s, on_line, **kw):
            self.timeout_s = timeout_s
            raise TimeoutError("wall-clock timeout")

    runner = TimeoutRunner()
    start = time.monotonic()
    result = asyncio.run(executor(runner).run(_req(timeout_s=3)))
    assert result.stop == Stop.TIMEOUT
    assert runner.timeout_s == 3  # the injected budget is forwarded, never invented
    assert time.monotonic() - start < 2  # bounded: no unbounded wait


def test_hanging_child_is_bounded_by_short_timeout(tmp_path: Path) -> None:
    """A3: a silent hanging child ends as Stop.TIMEOUT under a short injected timeout."""
    profile = CliProfile(
        name="sleeper",
        binary=sys.executable,
        new=["-c", "import time; time.sleep(30)"],
        resume=["-c", "import time; time.sleep(30)"],
        prompt_via="argv",
        parser="codex_jsonl",
    )
    ex = CliExecutor(spec(id="sleeper-x", profile="sleeper"), profile)
    start = time.monotonic()
    result = asyncio.run(ex.run(_req(timeout_s=1, workdir=tmp_path)))
    assert result.stop == Stop.TIMEOUT
    assert time.monotonic() - start < 10  # the 30s sleep must not run to completion


def test_broken_json_stdout_is_error_value_not_crash() -> None:
    """A3: unparseable stdout is a classified Stop.ERROR value, never an exception."""
    for exit_code in (0, 1):
        runner = FakeProcessRunner(lines=["{not json", "garbage"], exit_code=exit_code)
        result = asyncio.run(executor(runner).run(_req()))
        assert result.stop == Stop.ERROR
        assert result.error
        assert "Traceback" not in result.error


def test_exit_zero_with_error_stream_is_not_success() -> None:
    """A3: exit 0 but an error-shaped stream (turn.failed) must not be DONE."""
    lines = _done_lines("OK") + [
        json.dumps({"type": "turn.failed", "error": {"message": "boom failure"}})
    ]
    result = asyncio.run(executor(FakeProcessRunner(lines=lines, exit_code=0)).run(_req()))
    assert result.stop == Stop.ERROR
    assert result.error


def test_nonzero_exit_with_success_stream_is_not_success() -> None:
    """A3: nonzero exit with success-shaped text must not be DONE."""
    lines = [json.dumps({"type": "thread.started", "thread_id": "t1"})] + _done_lines("OK")
    runner = FakeProcessRunner(lines=lines, exit_code=1, stderr_tail="crash")
    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.ERROR


def test_secret_in_text_and_error_streams_is_redacted_everywhere() -> None:
    """A3: a secret sentinel in success text, failure stderr, timeout, events, or a
    raised runner error never reaches TurnResult/Event text or error details."""
    seen: list[str] = []
    ok = asyncio.run(
        executor(FakeProcessRunner(lines=_done_lines(f"answer {_SECRET} end"), exit_code=0)).run(
            _req(), on_event=lambda e: seen.append(e.text)
        )
    )
    assert ok.stop == Stop.DONE
    assert _SECRET not in ok.text and "[REDACTED]" in ok.text
    assert all(_SECRET not in text for text in seen)

    failed = asyncio.run(
        executor(FakeProcessRunner(lines=[], exit_code=1, stderr_tail=f"token {_SECRET}")).run(
            _req()
        )
    )
    assert _SECRET not in (failed.error or "")

    timed_out = asyncio.run(
        executor(
            FakeProcessRunner(
                lines=_done_lines(f"partial {_SECRET}"),
                exit_code=-1,
                timeout=True,
                stderr_tail=f"err {_SECRET}",
            )
        ).run(_req())
    )
    assert timed_out.stop == Stop.TIMEOUT
    assert _SECRET not in timed_out.text
    assert _SECRET not in (timed_out.error or "")

    literal = "myliteralvalue99"  # configured spec.env value, not a secret shape
    env_secret = asyncio.run(
        executor(
            FakeProcessRunner(lines=_done_lines(f"val {literal} end"), exit_code=0),
            spec(env={"MYTOK": literal}),
        ).run(_req())
    )
    assert literal not in env_secret.text

    class BoomRunner:
        async def run(self, *args, **kw):
            raise RuntimeError(f"boom {_SECRET}")

    raised = asyncio.run(executor(BoomRunner()).run(_req()))
    assert raised.stop == Stop.ERROR
    assert _SECRET not in (raised.error or "")


def test_invalid_workdir_error_redacts_configured_value(tmp_path: Path) -> None:
    secret = "configured-sentinel-value"
    runner = FakeProcessRunner()
    ex = executor(runner, spec(env={"SENSITIVE_VALUE": secret}))
    result = asyncio.run(ex.run(_req(workdir=tmp_path / secret)))

    assert result.stop == Stop.ERROR
    assert secret not in (result.error or "")
    assert "[REDACTED]" in (result.error or "")
    assert not runner.calls


def test_cli_waf_precedes_auth_and_quota_without_retry() -> None:
    for body in (
        "HTTP 403 <html>Cloudflare Access denied</html>",
        "HTTP 503 <html>Cloudflare rate limit</html>",
    ):
        runner = FakeProcessRunner(exit_code=1, stderr_tail=body)
        profile = CODEX.model_copy(update={"auth_patterns": ["access denied"]})
        result = asyncio.run(executor(runner, profile=profile).run(_req()))
        assert result.stop == Stop.ERROR
        assert result.error_kind == "waf_html"
        assert len(runner.calls) == 1


def test_cli_json_access_denied_remains_auth() -> None:
    runner = FakeProcessRunner(exit_code=1, stderr_tail='HTTP 403 {"error":"Access denied"}')
    profile = CODEX.model_copy(update={"auth_patterns": ["access denied"]})
    result = asyncio.run(executor(runner, profile=profile).run(_req()))
    assert result.stop == Stop.AUTH


def test_cli_local_failure_and_inactivity_are_structured() -> None:
    profile = CODEX.model_copy(update={"unavailable_patterns": ["cdp"]})
    runner = FakeProcessRunner(exit_code=1, stderr_tail="connection refused: cdp rate limit")
    result = asyncio.run(executor(runner, profile=profile).run(_req()))
    assert result.stop == Stop.ERROR and result.error_kind == "structural_local"
    assert len(runner.calls) == 1
    runner = FakeProcessRunner(timeout=True, stderr_tail="process killed after inactivity timeout")
    result = asyncio.run(executor(runner).run(_req()))
    assert result.stop == Stop.TIMEOUT and result.error_kind == "timeout_inactivity"
    assert len(runner.calls) == 1


def test_cli_stdout_cannot_claim_pre_send_failure() -> None:
    runner = FakeProcessRunner(lines=["tool output: connection refused HTTP 503"], exit_code=1)
    result = asyncio.run(executor(runner).run(_req()))
    assert result.error_kind != "pre_send_transient"
    assert len(runner.calls) == 1


def test_cli_proxy_407_uses_proxy_cooldown_not_account_auth(tmp_path: Path) -> None:
    import time

    from onechat.quota import QuotaBook
    from onechat.store import Store

    runner = FakeProcessRunner(
        exit_code=1, stderr_tail="Proxy Authentication Required (unauthorized) HTTP 407"
    )
    exe = executor(runner, profile=CODEX)
    result = asyncio.run(exe.run(_req()))
    assert result.stop == Stop.ERROR and result.error_kind == "proxy_auth"

    store = Store(tmp_path / "q.db")
    started = time.time()
    QuotaBook(store).record(exe.spec, result, "sess", None)
    cd = store.get_cooldown(exe.spec.id)
    assert cd is not None and cd["reason"] == "proxy_auth" and cd["strikes"] == 0
    assert 295 <= cd["until_ts"] - started <= 305
    store.close()


def test_cli_failure_categories_and_isolated_codex_argv() -> None:
    for message, stop, kind in (
        ("MCP server posthog: AuthRequired / 401 unauthorized", Stop.ERROR, "plugin_mcp_auth"),
        ("prompt is too long", Stop.ERROR, "context_overflow"),
        ("credit balance is too low", Stop.ERROR, "billing_credits"),
        ("You've hit your session limit", Stop.QUOTA, "session_quota"),
    ):
        runner = FakeProcessRunner(exit_code=1, stderr_tail=message)
        result = asyncio.run(executor(runner).run(_req()))
        assert (result.stop, result.error_kind) == (stop, kind)
    from onechat.executors.cli import build_argv

    argv, _ = build_argv(CODEX, spec(), _req(isolate_plugins=True))
    for flag in (
        "features.apps=false",
        "apps._default.enabled=false",
        "apps.posthog.enabled=false",
        "features.plugins=false",
    ):
        assert argv[argv.index(flag) - 1] == "-c"
    assert "mcp_servers.posthog.enabled=false" not in argv
    normal, _ = build_argv(CODEX, spec(), _req())
    assert "features.apps=false" not in normal


def test_packaged_codex_resume_options_precede_subcommand() -> None:
    import yaml

    from onechat.executors.cli import build_argv

    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/codex.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    argv, _ = build_argv(profile, spec(reasoning_effort="high"), _req(native_session_id="thread"))
    resume = argv.index("resume")
    assert all(argv.index(flag) < resume for flag in ("--json", "-m", "--sandbox", "-c"))
    assert argv[argv.index("thread") + 1 :] == ["Reply with the word PONG"]


def test_codex_large_prompt_uses_verified_stdin() -> None:
    import yaml

    from onechat.executors.cli import build_argv

    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/codex.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    prompt = "x" * (128 * 1024 + 1)
    argv, stdin = build_argv(profile, spec(), _req(prompt=prompt))
    assert stdin == prompt and prompt not in argv
    assert argv[-1] == "-"
    _, small = build_argv(profile, spec(), _req(prompt="small"))
    assert small is None


def test_claude_plugin_isolation_is_opt_in() -> None:
    import yaml

    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/claude.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    runner = FakeProcessRunner(exit_code=1)
    exe = executor(runner, profile=profile)
    asyncio.run(exe.run(_req(isolate_plugins=True)))
    assert "--strict-mcp-config" in runner.calls[0]["argv"]
    assert runner.calls[0]["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    normal = FakeProcessRunner(exit_code=1)
    asyncio.run(executor(normal, profile=profile).run(_req()))
    assert "--strict-mcp-config" not in normal.calls[0]["argv"]


def test_real_auth_in_stderr_not_overridden_by_stdout_tool_text() -> None:
    profile = CODEX.model_copy(update={"auth_patterns": ["401 unauthorized", "invalid api key"]})
    r1 = FakeProcessRunner(
        exit_code=1,
        stderr_tail="401 Unauthorized",
        lines=[
            '{"type":"item.completed","item":{"type":"mcp_tool_call","text":"mcp tools listed"}}'
        ],
    )
    res1 = asyncio.run(executor(r1, profile=profile).run(_req()))
    assert res1.stop == Stop.AUTH

    r2 = FakeProcessRunner(
        exit_code=1,
        stderr_tail="invalid api key",
        lines=["prompt is too long"],
    )
    res2 = asyncio.run(executor(r2, profile=profile).run(_req()))
    assert res2.stop == Stop.AUTH


def test_reconnecting_error_in_stderr_is_not_dropped_as_noise() -> None:
    runner = FakeProcessRunner(
        exit_code=1,
        stderr_tail="Error: failed while reconnecting to proxy: connection refused\n",
    )
    res = asyncio.run(executor(runner).run(_req()))
    assert "reconnecting to proxy" in (res.error or "")
    assert res.error != "no output"
    assert res.error_kind != "structural_local"


def test_cli_partial_output_prevents_pre_send_transient() -> None:
    runner = FakeProcessRunner(
        exit_code=1,
        stderr_tail="connection refused",
        lines=['{"type":"item.completed","item":{"type":"agent_message","text":"partial answer"}}'],
    )
    res = asyncio.run(executor(runner).run(_req()))
    assert res.error_kind != "pre_send_transient"


def test_codex_large_prompt_resume_stays_on_argv_until_verified() -> None:
    import yaml

    from onechat.executors.cli import build_argv

    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/codex.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    big = "x" * (128 * 1024 + 1)
    try:
        build_argv(profile, spec(), _req(prompt=big, native_session_id="thread-1"))
    except ValueError as exc:
        assert "argv limit" in str(exc)
    else:
        raise AssertionError("unverified large resume prompt should not use stdin '-'")


def test_cli_tool_event_redacts_cookie_and_password_without_stripping_paths() -> None:
    from onechat.contracts import Event

    events: list[Event] = []
    runner = FakeProcessRunner(
        lines=[
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": (
                            'curl -H "Cookie: sid=topsecret"\n'
                            '/Users/alice/app password="secretpass"'
                        ),
                    },
                }
            )
        ]
    )
    asyncio.run(executor(runner).run(_req(), on_event=events.append))
    tool = next(e.text for e in events if e.kind == "tool")
    assert "topsecret" not in tool
    assert "secretpass" not in tool
    assert "/Users/alice/app" in tool


def test_stderr_quota_not_overridden_by_stdout_context_or_billing_text() -> None:
    profile = CODEX.model_copy(update={"quota_patterns": ["429 too many requests"]})
    r1 = FakeProcessRunner(
        exit_code=1,
        stderr_tail="HTTP 429 Too Many Requests",
        lines=["context is too long for this file"],
    )
    res1 = asyncio.run(executor(r1, profile=profile).run(_req()))
    assert res1.stop == Stop.QUOTA and res1.error_kind == "session_quota"

    r2 = FakeProcessRunner(
        exit_code=1,
        stderr_tail="rate limit exceeded",
        lines=["credit balance is too low"],
    )
    res2 = asyncio.run(executor(r2, profile=profile).run(_req()))
    assert res2.stop == Stop.QUOTA


def test_child_env_inheritance_scrubs_injection_and_deduplicates_proxy(monkeypatch) -> None:
    from onechat.executors.cli import _child_env

    for key in (
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "ONECHAT_SESSION_ID",
        "NODE_OPTIONS",
        "GIT_DIR",
        "https_proxy",
    ):
        monkeypatch.setenv(key, "inherited")
    env = _child_env(
        spec(
            inherit_env=True,
            env={"HTTPS_PROXY": "configured", "LD_PRELOAD": "/evil.so"},
        )
    )
    assert (
        not {
            "LD_PRELOAD",
            "DYLD_INSERT_LIBRARIES",
            "ONECHAT_SESSION_ID",
            "NODE_OPTIONS",
            "GIT_DIR",
            "https_proxy",
        }
        & env.keys()
    )
    assert env["HTTPS_PROXY"] == "configured"
    assert "127.0.0.1" in env["NO_PROXY"]


def test_agy_resource_exhausted_is_quota() -> None:
    import yaml

    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/agy.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    runner = FakeProcessRunner(lines=[], stderr_tail="RESOURCE_EXHAUSTED: PerDay", exit_code=1)
    result = asyncio.run(executor(runner, profile=profile).run(_req()))
    assert result.stop == Stop.QUOTA


def test_cli_executor_unexpected_exception_sets_unconfirmed_served_reason() -> None:
    class BoomRunner(FakeProcessRunner):
        async def run(self, *args, **kwargs):
            raise RuntimeError("boom")

    res = asyncio.run(executor(BoomRunner()).run(_req()))
    assert res.stop == Stop.ERROR
    assert res.served_model is None
    assert res.served_model_reason == "unconfirmed"


def test_claude_event_reset_takes_precedence(monkeypatch) -> None:
    from datetime import UTC, datetime

    import yaml

    import onechat.executors.cli as cli_module

    monkeypatch.setattr(cli_module, "_utc_now", lambda: datetime.fromtimestamp(1893456000, UTC))
    lines = [
        json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "rejected", "resetsAt": 1893456005000},
            }
        ),
        json.dumps(
            {"type": "result", "subtype": "error", "result": "rate limit exceeded, retry after 1s"}
        ),
    ]
    runner = FakeProcessRunner(lines=lines, exit_code=1)
    path = Path(__file__).resolve().parents[1] / "src/onechat/profiles/claude.yaml"
    profile = CliProfile(**yaml.safe_load(path.read_text()))
    result = asyncio.run(executor(runner, profile=profile).run(_req()))
    assert result.retry_after_s == 5

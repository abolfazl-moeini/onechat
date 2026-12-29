"""CliExecutor (Plan 02 §6.2 / T07): profile-driven argv templates + incremental sink.

Classification order (T07): TIMEOUT first; exit 0 without parsed.error is DONE when the
turn produced text or tool events; quota/auth patterns match ONLY on non-zero exit or
parsed.error. Every parse/classify exception becomes an ERROR TurnResult (Rule 8).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from ..config import CliProfile
from ..contracts import ExecutorSpec, OnEvent, Stop, TurnRequest, TurnResult
from ..model_match import sanitize_served_model, served_model_reason
from ..quota import MAX_RETRY_AFTER_S, parse_retry_after
from ..redact import make_diagnostic_redactor, make_redactor, make_secret_redactor
from ..selector import is_high_effort_benchmark
from ..transport import ErrorKind, classify_cli_failure_text, classify_transport_error
from .parsers import StreamParser
from .process import ProcessRunner, ProcResult

_PLACEHOLDER_RE = re.compile(r"\{(model|prompt|session_id|workdir)\}")
_QUOTA_RE = re.compile(
    r"\b(?:limit reach(?:ed)?|quota(?: exceeded)?|rate limit(?: exceeded)?|"
    r"http\s*429|status[:\s]*429|\b429\b)\b",
    re.I,
)
_MAX_ARGV_PROMPT_BYTES = 128 * 1024
_UNSAFE_TRUE = {"1", "true", "yes", "on"}
_INHERIT_BLOCKED_KEYS = frozenset(
    {"LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "NODE_OPTIONS", "ONECHAT_SESSION_ID"}
)
_ALWAYS_BLOCKED_KEYS = frozenset({"LD_PRELOAD", "DYLD_INSERT_LIBRARIES"})
_PROXY_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})
_SAFE_ENV_KEYS = frozenset(
    {
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "SHELL",
        "TERM",
        "TMPDIR",
        "PWD",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    }
)


def unsafe_auto_allowed() -> bool:
    """Permissive CLI flags require an explicit opt-in."""
    return os.environ.get("ONECHAT_ALLOW_UNSAFE", "").strip().lower() in _UNSAFE_TRUE


def _child_env(spec: ExecutorSpec) -> dict[str, str]:
    """Minimal environment by default; opt into full inheritance per executor."""
    if spec.inherit_env:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _INHERIT_BLOCKED_KEYS and not key.startswith("GIT_")
        }
    else:
        env = {
            key: value
            for key, value in os.environ.items()
            if key in _SAFE_ENV_KEYS or key.startswith("LC_")
        }
    env.pop("ONECHAT_SESSION_ID", None)
    for key, value in spec.env.items():
        if key in _ALWAYS_BLOCKED_KEYS:
            continue
        if key.upper() in _PROXY_KEYS:
            for existing in list(env):
                if existing.upper() == key.upper():
                    del env[existing]
        env[key] = value
    has_proxy = any(
        value for key, value in env.items() if key.upper() in _PROXY_KEYS - {"NO_PROXY"}
    )
    if has_proxy and not any(key.upper() == "NO_PROXY" for key in env):
        env["NO_PROXY"] = "localhost,127.0.0.1"
    return env


def _effort_flags(profile: CliProfile, prompt: str, spec: ExecutorSpec | None = None) -> list[str]:
    effort = (
        spec.reasoning_effort
        if spec and spec.reasoning_effort
        else ("high" if is_high_effort_benchmark(prompt) else "medium")
    )
    bin_name = Path(profile.binary).name.lower()
    if profile.name == "codex" or bin_name == "codex":
        return ["-c", f'model_reasoning_effort="{effort}"']
    if profile.name in ("claude", "agy") or bin_name in ("claude", "agy"):
        return ["--effort", effort]
    return []


def _resolved_model(profile: CliProfile, spec: ExecutorSpec) -> str:
    bin_name = Path(profile.binary).name.lower()
    if (
        (profile.name == "opencode" or bin_name == "opencode")
        and spec.reasoning_effort
        and "#" not in spec.model
    ):
        return f"{spec.model}#{spec.reasoning_effort}"
    return spec.model


def build_argv(
    profile: CliProfile, spec: ExecutorSpec, req: TurnRequest
) -> tuple[list[str], str | None]:
    """Expand the new/resume template in ONE pass (values are never re-expanded).
    A flag-looking prompt in a positional slot gets a '--' separator (T07)."""
    template = profile.resume if req.native_session_id else profile.new
    resolved_workdir = str(Path(req.workdir).expanduser().resolve())
    values = {
        "model": _resolved_model(profile, spec),
        "session_id": req.native_session_id or "",
        "prompt": req.prompt,
        "workdir": resolved_workdir,
    }
    large = len(req.prompt.encode("utf-8")) > _MAX_ARGV_PROMPT_BYTES
    via_stdin = profile.prompt_via == "stdin" or (
        profile.large_prompt_via_stdin and large and not req.native_session_id
    )
    if not via_stdin and large:
        raise ValueError("prompt exceeds the safe argv limit; use a profile with prompt_via: stdin")
    flag_like = req.prompt.startswith("-")
    effort_args = _effort_flags(profile, req.prompt, spec)
    has_effort = any(
        "model_reasoning_effort" in a or "--effort" in a for a in (*template, *profile.auto)
    )
    argv: list[str] = []
    positional_prompt = _prompt_slot_is_positional(template)
    for element in template:
        if element == "{auto}":
            argv.extend(profile.auto)
            if req.isolate_plugins and profile.name == "claude":
                argv.append("--strict-mcp-config")
            if req.isolate_plugins and profile.name == "codex":
                argv.extend(
                    [
                        "-c",
                        "features.apps=false",
                        "-c",
                        "apps._default.enabled=false",
                        "-c",
                        "apps.posthog.enabled=false",
                        "-c",
                        "features.plugins=false",
                    ]
                )
            if unsafe_auto_allowed():
                argv.extend(profile.unsafe_auto)
            if effort_args and not has_effort:
                argv.extend(effort_args)
            continue
        if element == "{prompt}":
            if via_stdin:
                if profile.name == "codex":
                    argv.append("-")
                continue  # prompt rides stdin
            if flag_like and profile.prompt_separator and positional_prompt:
                argv.append("--")
        argv.append(_PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], element))
    return argv, req.prompt if via_stdin else None


def _prompt_slot_is_positional(template: list[str]) -> bool:
    """M-50: decide from the TEMPLATE whether {prompt} is a positional argument.

    Walking back past `{auto}` (it may expand to flags or to nothing): a literal
    option such as `--prompt` or `-p` makes the prompt that option's VALUE, so
    inserting `--` there would turn the prompt into flags. Placeholders expand to
    values and a plain literal is a subcommand — both leave the prompt positional.
    """
    try:
        index = template.index("{prompt}")
    except ValueError:
        return True
    for element in reversed(template[:index]):
        if element == "{auto}":
            continue
        if _PLACEHOLDER_RE.fullmatch(element):
            return True
        return not element.startswith("-")
    return True


def _elapsed(start: float) -> float:
    return max(time.monotonic() - start, 1e-6)


def _utc_now():
    return datetime.now(UTC)


class CliExecutor:
    """One CLI backend instance. run() never raises for backend problems."""

    def __init__(
        self,
        spec: ExecutorSpec,
        profile: CliProfile,
        runner: ProcessRunner | None = None,
        which: callable = shutil.which,  # type: ignore[assignment]
    ) -> None:
        self.spec = spec
        self.profile = profile
        self._runner: ProcessRunner = runner or _default_runner()
        self._which = which
        self._diagnostic = make_diagnostic_redactor(
            list(self.spec.env.keys()), extra_values=self.spec.env.values()
        )
        self._redact = make_redactor(
            list(self.spec.env.keys()), extra_values=self.spec.env.values()
        )
        self._secret_redact = make_secret_redactor(
            list(self.spec.env.keys()), extra_values=self.spec.env.values()
        )

    def available(self) -> bool:
        return self._which(self.profile.binary) is not None

    async def run(self, req: TurnRequest, on_event: OnEvent | None = None) -> TurnResult:
        start = time.monotonic()
        try:
            workdir_path = Path(req.workdir).expanduser().resolve()
            if not workdir_path.is_dir():
                return TurnResult(
                    stop=Stop.ERROR,
                    error="Workdir does not exist or is not a directory: "
                    + self._diagnostic(str(workdir_path)),
                    duration_s=_elapsed(start),
                )
            stream = StreamParser(self.profile.parser)  # unknown parser: honest ERROR (T07)
            template_argv, stdin_prompt = build_argv(self.profile, self.spec, req)
            argv = [self.profile.binary, *template_argv]
            env = _child_env(self.spec)
            if req.isolate_plugins and self.profile.name == "claude":
                env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
            env["ONECHAT_WORKDIR"] = str(workdir_path)
            if req.native_session_id:
                env["ONECHAT_SESSION_ID"] = req.native_session_id
            kwargs = {}
            if getattr(self._runner, "supports_inactivity_timeout", False):
                kwargs["inactivity_timeout_s"] = req.inactivity_timeout_s
            proc = await self._runner.run(
                argv,
                workdir_path,
                env,
                stdin_prompt,
                req.timeout_s,
                on_line=self._line_sink(stream, on_event),
                **kwargs,
            )
            parsed = stream.finalize()
            parsed = parsed.model_copy(update={"text": self._redact(parsed.text)})
            result = self._classify(proc, parsed, _elapsed(start))
            served = sanitize_served_model(getattr(parsed, "model", None))
            return result.model_copy(
                update={
                    "served_model": served,
                    "served_model_reason": served_model_reason(
                        served, had_model_call=self._had_call(parsed, result)
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001 - boundary: backend problems are values
            stop = Stop.TIMEOUT if isinstance(exc, TimeoutError) else Stop.ERROR
            return TurnResult(
                stop=stop,
                error=self._diagnostic(f"{type(exc).__name__}: {exc}"),
                duration_s=_elapsed(start),
                served_model_reason="unconfirmed",
            )

    @staticmethod
    def _had_call(parsed, result: TurnResult) -> bool | None:
        if (
            parsed.text
            or parsed.usage.output_tokens > 0
            or any(e.kind == "tool" for e in parsed.events)
        ):
            return True
        if result.error_kind in ("pre_send_transient", "structural_local", "model_unavailable"):
            return False
        return None

    def _line_sink(self, stream: StreamParser, on_event: OnEvent | None) -> callable:  # type: ignore[annotation]
        def sink(line: str) -> None:
            if on_event is not None:
                for event in stream.feed(line):  # O(N): each line parsed exactly once (T07)
                    with contextlib.suppress(Exception):
                        on_event(event.model_copy(update={"text": self._secret_redact(event.text)}))
            else:
                stream.feed(line)

        return sink

    def _classify(self, proc: ProcResult, parsed, duration: float) -> TurnResult:
        """Order per T07: timeout -> healthy exit -> quota/auth (failure text only)."""
        if proc.timed_out:
            raw_detail = " ".join(p for p in (parsed.error, proc.stderr_tail) if p).strip()
            kind = (
                "timeout_inactivity"
                if "inactivity timeout" in raw_detail.lower()
                else "timeout_wall"
            )
            detail = self._diagnostic(
                " ".join(p for p in (parsed.error, proc.stderr_tail) if p).strip()
            )
            return TurnResult(
                stop=Stop.TIMEOUT,
                error_kind=kind,
                text=parsed.text,
                error=detail,
                native_session_id=parsed.session_id,
                usage=parsed.usage,
                duration_s=duration,
            )
        if proc.exit_code == 0 and parsed.error is None:
            healthy = bool(parsed.text) or any(e.kind == "tool" for e in parsed.events)
            if healthy:
                return TurnResult(
                    stop=Stop.DONE,
                    text=parsed.text,
                    native_session_id=parsed.session_id,
                    usage=parsed.usage,
                    duration_s=duration,
                )
            return TurnResult(
                stop=Stop.ERROR,
                text=parsed.text,
                error=self._diagnostic("no output"),
                native_session_id=parsed.session_id,
                usage=parsed.usage,
                duration_s=duration,
            )
        return self._classify_failure(proc, parsed, duration)

    def _failure_kind(
        self, error_text: str, *, text: str = "", output_tokens: int = 0
    ) -> ErrorKind | None:
        lowered = error_text.lower()
        if any(pattern.lower() in lowered for pattern in self.profile.unavailable_patterns):
            return "structural_local"
        kind, _ = classify_transport_error(
            RuntimeError(error_text), text=text, output_tokens=output_tokens
        )
        return (
            kind
            if kind in ("waf_html", "structural_local", "proxy_auth", "pre_send_transient")
            else None
        )

    def _stdout_failure_sources(self, proc: ProcResult) -> list[str]:
        sources = []
        for line in proc.stdout_lines[-50:]:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                event = None
            if isinstance(event, dict) and event.get("type") == "system":
                continue
            if line.strip():
                sources.append(line)
        return sources

    def _classify_cli_kind(self, sources: list[str]) -> ErrorKind | None:
        for source in sources:
            kind = classify_cli_failure_text(source)
            if kind is not None:
                return kind
        return None

    def _quota_result(
        self, error_text: str, retry_text: str, base: dict, reset_at: float | None = None
    ) -> TurnResult:
        now = _utc_now()
        if reset_at is not None:
            delay = min(MAX_RETRY_AFTER_S, max(0, math.ceil(reset_at - now.timestamp())))
        else:
            delay = parse_retry_after(retry_text, now)
            if delay is None:
                delay = parse_retry_after(error_text, now)
        return TurnResult(
            stop=Stop.QUOTA,
            error_kind="session_quota",
            error=self._diagnostic(error_text),
            retry_after_s=delay,
            **base,
        )

    def _classify_diagnostic(
        self, parsed, diagnostic: str, error_text: str, base: dict
    ) -> TurnResult | None:
        has_tool = any(e.kind == "tool" for e in parsed.events)
        out_tokens = max(parsed.usage.output_tokens, 1 if has_tool else 0)
        kind = self._failure_kind(diagnostic, text=parsed.text, output_tokens=out_tokens)
        if kind:
            return TurnResult(
                stop=Stop.ERROR, error_kind=kind, error=self._diagnostic(error_text), **base
            )
        diag_sources = [part for part in (parsed.error, diagnostic) if part and part.strip()]
        diag_kind = self._classify_cli_kind(diag_sources)
        if diag_kind in (
            "context_overflow",
            "billing_credits",
            "plugin_mcp_auth",
            "runner_local",
            "model_unavailable",
        ):
            return TurnResult(
                stop=Stop.ERROR, error_kind=diag_kind, error=self._diagnostic(error_text), **base
            )
        if diag_kind == "session_quota":
            return self._quota_result(error_text, diagnostic, base, parsed.quota_reset_at)
        diag_lower = diagnostic.lower()
        if any(p.lower() in diag_lower for p in self.profile.auth_patterns):
            return TurnResult(
                stop=Stop.AUTH, error_kind="other", error=self._diagnostic(error_text), **base
            )
        diag_quota = any(p.lower() in diag_lower for p in self.profile.quota_patterns) or bool(
            _QUOTA_RE.search(diag_lower)
        )
        if diag_quota:
            return self._quota_result(error_text, diagnostic, base, parsed.quota_reset_at)
        return None

    def _classify_failure(self, proc: ProcResult, parsed, duration: float) -> TurnResult:
        stdout_tail = "\n".join(proc.stdout_lines[-50:])[-8000:]
        error_text = " ".join(
            part for part in (parsed.error, proc.stderr_tail, stdout_tail) if part
        ).strip()
        lowered = error_text.lower()
        diagnostic = " ".join(part for part in (parsed.error, proc.stderr_tail) if part).strip()
        base = dict(
            text=parsed.text,
            native_session_id=parsed.session_id,
            usage=parsed.usage,
            duration_s=duration,
        )
        decided = self._classify_diagnostic(parsed, diagnostic, error_text, base)
        if decided is not None:
            return decided
        kind = self._classify_cli_kind(self._stdout_failure_sources(proc))
        if kind in (
            "context_overflow",
            "billing_credits",
            "plugin_mcp_auth",
            "runner_local",
            "model_unavailable",
        ):
            return TurnResult(
                stop=Stop.ERROR, error_kind=kind, error=self._diagnostic(error_text), **base
            )
        is_quota = (
            kind == "session_quota"
            or any(p.lower() in lowered for p in self.profile.quota_patterns)
            or bool(_QUOTA_RE.search(lowered))
        )
        if is_quota:
            return self._quota_result(error_text, error_text, base, parsed.quota_reset_at)
        if any(p.lower() in lowered for p in self.profile.auth_patterns):
            return TurnResult(
                stop=Stop.AUTH, error_kind="other", error=self._diagnostic(error_text), **base
            )
        return TurnResult(
            stop=Stop.ERROR, error=self._diagnostic(error_text or "no output"), **base
        )


def _default_runner() -> ProcessRunner:
    from .process import AsyncProcessRunner

    return AsyncProcessRunner()

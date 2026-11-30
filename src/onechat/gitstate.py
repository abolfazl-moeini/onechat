"""Git workspace state (Plan 03 §3 / T11): short status + diff stat for handoff briefs."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from pathlib import Path

MAX_CHARS = 2000
MAX_GIT_OUTPUT_BYTES = 64 * 1024


def _git_env() -> dict[str, str]:
    """Minimal Git environment: never inherit repo-redirecting GIT_* variables."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_cmd(*args: str) -> list[str]:
    """Disable repository-controlled helpers (fsmonitor/external diff) during inspection."""
    return [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.external=",
        *args,
    ]


def _run_git_sync(args: list[str], workdir: Path) -> tuple[int, str]:
    """Run Git with a hard output cap so a huge repository cannot exhaust memory."""
    try:
        proc = subprocess.Popen(
            _git_cmd(*args),
            cwd=str(workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(),
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    try:
        out = proc.stdout.read(MAX_GIT_OUTPUT_BYTES) if proc.stdout else b""
        truncated = bool(proc.stdout and proc.stdout.read(1))
        if truncated:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            rc = proc.wait()
        if truncated:
            rc = 0
    except (OSError, subprocess.SubprocessError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        return 1, ""
    return rc, out.decode("utf-8", errors="replace")


def git_state(workdir: Path, max_chars: int = MAX_CHARS) -> str:
    """`git status --short` + staged/unstaged diff stat, truncated. '' when not a repo."""
    status_rc, status_out = _run_git_sync(["status", "--short"], workdir)
    if status_rc != 0:
        return ""
    parts = [status_out.strip()]
    for args in (
        ["diff", "--cached", "--no-ext-diff", "--stat"],
        ["diff", "--no-ext-diff", "--stat"],
    ):
        rc, out = _run_git_sync(args, workdir)
        if rc == 0 and out.strip():
            parts.append(out.strip())
    text = "\n".join(p for p in parts if p)
    return text[:max_chars]


async def async_git_state(workdir: Path, max_chars: int = MAX_CHARS) -> str:
    """Async variant (T11): staged + unstaged diff stat via create_subprocess_exec —
    the event loop never blocks on git. '' immediately when not a git repo."""
    try:
        status = await asyncio.create_subprocess_exec(
            *_git_cmd("status", "--short"),
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_git_env(),
        )
        out, _ = await _communicate_or_kill(status, timeout=10)
    except (TimeoutError, OSError, subprocess.SubprocessError):
        return ""
    if status.returncode != 0:
        return ""
    parts = [out.decode("utf-8", errors="replace").strip()]
    for diff_args in (
        ["diff", "--cached", "--no-ext-diff", "--stat"],
        ["diff", "--no-ext-diff", "--stat"],
    ):
        text = await _git_out(_git_cmd(*diff_args), workdir)
        if text:
            parts.append(text)
    return "\n".join(p for p in parts if p)[:max_chars]


async def _git_out(args: list[str], workdir: Path) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_git_env(),
        )
        out, _ = await _communicate_or_kill(proc, timeout=10)
    except (TimeoutError, OSError, subprocess.SubprocessError):
        return ""
    return out.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else ""


async def _communicate_or_kill(
    proc: asyncio.subprocess.Process, timeout: int
) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise

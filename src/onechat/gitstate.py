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
MAX_ROOT_OUTPUT_BYTES = 4096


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


def _run_git_sync(
    args: list[str],
    workdir: Path,
    *,
    max_bytes: int | None = None,
    allow_truncated: bool = True,
) -> tuple[int, str]:
    """Run Git with a hard output cap so a huge repository cannot exhaust memory."""
    limit = MAX_GIT_OUTPUT_BYTES if max_bytes is None else max_bytes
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
        out = proc.stdout.read(limit) if proc.stdout else b""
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
            rc = 0 if allow_truncated else 1
    except (OSError, subprocess.SubprocessError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        return 1, ""
    return rc, out.decode("utf-8", errors="replace")


def _is_repo_root(workdir: Path, output: str) -> bool:
    try:
        return bool(output.strip()) and Path(output.strip()).resolve() == workdir.resolve()
    except (OSError, ValueError):
        return False


def git_state(workdir: Path, max_chars: int = MAX_CHARS) -> str:
    """`git status --short` + staged/unstaged diff stat, truncated. '' when not a repo."""
    root_rc, root = _run_git_sync(
        ["rev-parse", "--show-toplevel"],
        workdir,
        max_bytes=MAX_ROOT_OUTPUT_BYTES,
        allow_truncated=False,
    )
    if root_rc or not _is_repo_root(workdir, root):
        return ""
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
    root_rc, root = await _git_capture(
        _git_cmd("rev-parse", "--show-toplevel"),
        workdir,
        max_bytes=MAX_ROOT_OUTPUT_BYTES,
        allow_truncated=False,
    )
    if root_rc or not _is_repo_root(workdir, root.decode("utf-8", errors="replace")):
        return ""
    rc, out = await _git_capture(_git_cmd("status", "--short"), workdir)
    if rc != 0:
        return ""
    parts = [out.decode("utf-8", errors="replace").strip()]
    for diff_args in (
        ["diff", "--cached", "--no-ext-diff", "--stat"],
        ["diff", "--no-ext-diff", "--stat"],
    ):
        diff_rc, diff_out = await _git_capture(_git_cmd(*diff_args), workdir)
        text = diff_out.decode("utf-8", errors="replace").strip() if diff_rc == 0 else ""
        if text:
            parts.append(text)
    return "\n".join(p for p in parts if p)[:max_chars]


async def _kill_proc_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def _git_capture(
    args: list[str],
    workdir: Path,
    timeout: int = 10,
    *,
    max_bytes: int | None = None,
    allow_truncated: bool = True,
) -> tuple[int, bytes]:
    """Run Git with a bounded stdout buffer (M-07); truncated output counts as success."""
    limit = MAX_GIT_OUTPUT_BYTES if max_bytes is None else max_bytes
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_git_env(),
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, b""
    if proc.stdout is None:  # defensive: PIPE was requested, so this never happens
        await _kill_proc_group(proc)
        return 1, b""
    try:
        async with asyncio.timeout(timeout):  # one global bound, not per read
            chunks: list[bytes] = []
            budget = limit
            while budget > 0:
                chunk = await proc.stdout.read(min(budget, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                budget -= len(chunk)
            overrun = False
            if budget <= 0:  # budget exhausted: is there more? (a short read is not overrun)
                overrun = bool(await proc.stdout.read(1))
                if overrun:  # a huge repository must not exhaust memory: keep the prefix
                    await _kill_proc_group(proc)
            if not overrun:
                await proc.wait()
        rc = (0 if allow_truncated else 1) if overrun else int(proc.returncode or 0)
        return rc, b"".join(chunks)
    except asyncio.CancelledError:
        await _kill_proc_group(proc)
        raise
    except (TimeoutError, OSError, subprocess.SubprocessError):
        await _kill_proc_group(proc)
        return 1, b""

"""ProcessRunner protocol + asyncio implementation (Plan 02 §6.1 / T05).

Chunked stdout reads (arbitrary lines up to 4 MiB never raise ValueError), stdin fed
concurrently (broken-pipe safe when the child exits early), rolling 4 KiB stderr tail,
and full process-group termination on timeout AND cancellation (no orphan leaks).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from .process_stderr import StderrLines
from .process_tree import (
    collect_signal_plan,
    collect_signal_targets,
    protected_groups,
    read_process_table,
)

STDERR_TAIL_BYTES = 4096
KILL_GRACE_S = 5.0
STDOUT_CHUNK_BYTES = 65536
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_STDOUT_TOTAL_BYTES = 8 * 1024 * 1024
_SOFT_PIPE_ERRORS = (BrokenPipeError, ConnectionResetError)


class ProcResult(BaseModel):
    exit_code: int
    stdout_lines: list[str]
    stderr_tail: str
    timed_out: bool


class ProcessRunner(Protocol):
    supports_inactivity_timeout: bool = False

    async def run(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str] | None,
        stdin: str | None,
        timeout_s: int,
        on_line: Callable[[str], None],
        inactivity_timeout_s: float | None = None,
    ) -> ProcResult: ...


class AsyncProcessRunner:
    """Runs one subprocess in its own process group; streams stdout lines to on_line."""

    supports_inactivity_timeout: bool = True

    def __init__(self, process_table_reader=read_process_table) -> None:
        self._reader = process_table_reader
        self._trees: dict[int, tuple[str | None, set[int], set[int], set[int]]] = {}
        self._direct: dict[int, dict[int, str]] = {}

    async def _snapshot(self, pid: int) -> None:
        rows = await asyncio.to_thread(self._reader)
        pids, groups = protected_groups(rows or [], os.getpid())
        start = next((r.lstart for r in rows or [] if r.pid == pid), None)
        self._trees[pid] = (start, {pid}, pids, groups)
        if rows is not None:
            collect_signal_targets(pid, rows, self._trees[pid][1], pids, groups, root_start=start)

    async def _refresh_tree(self, pid: int) -> None:
        state = self._trees.get(pid)
        if state is None:
            return
        start, known, pids, groups = state
        rows = await asyncio.to_thread(self._reader)
        collect_signal_targets(pid, rows, known, pids, groups, root_start=start)

    async def run(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str] | None,
        stdin: str | None,
        timeout_s: int,
        on_line: Callable[[str], None],
        inactivity_timeout_s: float | None = None,
    ) -> ProcResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout_lines: list[str] = []
        stderr_buf = bytearray()
        stdout_budget = [MAX_STDOUT_TOTAL_BYTES]
        timed_out = False
        try:
            await self._snapshot(proc.pid)
            await self._run_with_watchdogs(
                proc,
                stdin,
                on_line,
                stdout_lines,
                stderr_buf,
                timeout_s,
                inactivity_timeout_s,
                stdout_budget,
            )
        except TimeoutError:
            timed_out = True
        finally:
            await self._terminate_group(proc)
            self._trees.pop(proc.pid, None)
            self._direct.pop(proc.pid, None)
        return ProcResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout_lines=stdout_lines,
            stderr_tail=bytes(stderr_buf).decode("utf-8", errors="replace"),
            timed_out=timed_out,
        )

    async def _run_with_watchdogs(
        self,
        proc: asyncio.subprocess.Process,
        stdin: str | None,
        on_line: Callable[[str], None],
        stdout_lines: list[str],
        stderr_buf: bytearray,
        timeout_s: int,
        inactivity_s: float | None,
        stdout_budget: list[int],
    ) -> None:
        last_active = [time.monotonic()]
        drive_task = asyncio.ensure_future(
            self._drive(proc, stdin, on_line, stdout_lines, stderr_buf, last_active, stdout_budget)
        )
        wall_deadline = time.monotonic() + timeout_s
        next_snapshot = time.monotonic() + 1
        try:
            while not drive_task.done():
                now = time.monotonic()
                if now >= wall_deadline:
                    raise TimeoutError("wall-clock timeout")
                if inactivity_s and inactivity_s > 0 and (now - last_active[0]) >= inactivity_s:
                    msg = b"\n[onechat watchdog: process killed after inactivity timeout]\n"
                    stderr_buf.extend(msg)
                    raise TimeoutError("inactivity timeout")
                step = 0.5
                if inactivity_s and inactivity_s > 0:
                    step = min(step, max(0.05, inactivity_s - (now - last_active[0])))
                if now >= next_snapshot:
                    await self._refresh_tree(proc.pid)
                    next_snapshot = time.monotonic() + 1
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(drive_task), timeout=step)
            await drive_task
        except (TimeoutError, asyncio.CancelledError):
            raise
        except Exception:
            await self._terminate_group(proc)  # parser/pump failure: stop the child too
            raise
        finally:
            if not drive_task.done():
                drive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await drive_task

    async def _drive(
        self,
        proc: asyncio.subprocess.Process,
        stdin: str | None,
        on_line: Callable[[str], None],
        stdout_lines: list[str],
        stderr_buf: bytearray,
        last_active: list[float] | None = None,
        stdout_budget: list[int] | None = None,
    ) -> None:
        """stdin feed, both pumps and proc.wait() run concurrently (no pipe deadlocks)."""
        feed = asyncio.ensure_future(self._feed_stdin(proc, stdin))
        pump_out = asyncio.ensure_future(
            self._pump_lines(proc.stdout, on_line, stdout_lines, last_active, stdout_budget)
        )
        pump_err = asyncio.ensure_future(self._pump_stderr(proc.stderr, stderr_buf, last_active))
        wait_task = asyncio.ensure_future(proc.wait())
        pumps = {feed, pump_out, pump_err}
        try:
            exited_at: float | None = None
            while pumps or proc.returncode is None:
                now = time.monotonic()
                if proc.returncode is not None:
                    if exited_at is None:
                        exited_at = now
                        await self._refresh_tree(proc.pid)
                    active = max(exited_at, last_active[0] if last_active else exited_at)
                    if now - active >= 0.75 or now - exited_at >= 5:
                        break
                watch = set(pumps)
                if not wait_task.done():
                    watch.add(wait_task)
                if not watch:
                    break
                done, _ = await asyncio.wait(
                    watch, timeout=0.1, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if task is wait_task:
                        continue
                    pumps.discard(task)
                    exc = task.exception()
                    if isinstance(exc, Exception) and not isinstance(exc, _SOFT_PIPE_ERRORS):
                        raise exc
        finally:
            for task in pumps:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(*pumps, return_exceptions=True)
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_task

    async def _feed_stdin(self, proc: asyncio.subprocess.Process, stdin_text: str | None) -> None:
        if stdin_text is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except _SOFT_PIPE_ERRORS:
            pass  # child exited before reading stdin; the exit code carries the outcome

    async def _pump_lines(
        self,
        stream: asyncio.StreamReader | None,
        on_line: Callable[[str], None],
        sink: list[str],
        last_active: list[float] | None = None,
        budget: list[int] | None = None,
    ) -> None:
        """65536-byte chunked reads: split on newlines, cap a single line at 4 MiB."""
        if stream is None:
            return
        buf = b""
        while True:
            chunk = await stream.read(STDOUT_CHUNK_BYTES)
            if not chunk:
                break
            if last_active is not None:
                last_active[0] = time.monotonic()
            buf += chunk
            while b"\n" in buf or len(buf) >= MAX_LINE_BYTES:
                if b"\n" in buf:
                    raw, _, buf = buf.partition(b"\n")
                else:  # pathological unterminated line: emit capped chunk, keep memory bounded
                    raw, buf = buf[:MAX_LINE_BYTES], buf[MAX_LINE_BYTES:]
                line = raw.decode("utf-8", errors="replace").rstrip("\r")
                if budget is not None and budget[0] <= 0:
                    sink.append(line[:4096])
                    if len(sink) > 50:
                        del sink[:-50]
                else:
                    if budget is not None:
                        budget[0] -= len(raw) + 1
                    sink.append(line)
                on_line(line)
        if buf:
            line = buf.decode("utf-8", errors="replace").rstrip("\r")
            if budget is not None and budget[0] <= 0:
                sink.append(line[:4096])
                if len(sink) > 50:
                    del sink[:-50]
            else:
                sink.append(line)
            on_line(line)

    async def _pump_stderr(
        self,
        stream: asyncio.StreamReader | None,
        buf: bytearray,
        last_active: list[float] | None = None,
    ) -> None:
        lines = StderrLines()
        while stream is not None:
            raw = await stream.read(1024)
            if not raw:
                break
            if last_active is not None:
                last_active[0] = time.monotonic()
            buf[:] = lines.feed(raw, max_bytes=STDERR_TAIL_BYTES)

    async def _targets(self, pid: int, *, unreaped: bool = False) -> set[int]:
        if pid <= 1 or pid == os.getpgrp():
            return set()
        state = self._trees.get(pid)
        rows = await asyncio.to_thread(self._reader)
        if state is None:
            return set()
        start, known, pids, groups = state
        if not rows:
            self._direct[pid] = {}
            return {group for group in ({pid} | known) if group > 1 and group not in groups}
        targets, direct = collect_signal_plan(pid, rows, known, pids, groups, root_start=start)
        self._direct[pid] = direct
        return targets

    async def _terminate_untracked(self, proc: asyncio.subprocess.Process) -> None:
        # Snapshot may have been cancelled before it could record the new session.
        if proc.pid <= 1 or getattr(proc, "returncode", 0) is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(proc.pid) != proc.pid or proc.pid == os.getpgrp():
                return
            os.killpg(proc.pid, signal.SIGTERM)
            await asyncio.sleep(0.2)
            os.killpg(proc.pid, signal.SIGKILL)
        if getattr(proc, "returncode", None) is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=1)

    async def _terminate_group(self, proc: asyncio.subprocess.Process) -> None:
        if proc.pid not in self._trees:
            await self._terminate_untracked(proc)
            return
        unreaped = getattr(proc, "returncode", None) is None
        targets = await self._targets(proc.pid, unreaped=unreaped)
        direct = self._direct.get(proc.pid, {}).copy()
        for group in targets:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGTERM)
        if targets or direct:
            await asyncio.sleep(0.2)
            for group in targets:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(group, signal.SIGSTOP)
            self._direct.pop(proc.pid, None)
            second = await self._targets(
                proc.pid, unreaped=getattr(proc, "returncode", None) is None
            )
            for group in targets | second:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(group, signal.SIGKILL)
            current = self._direct.get(proc.pid, {})
            for pid, start in direct.items():
                if current.get(pid) == start:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
        if getattr(proc, "returncode", None) is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=1)

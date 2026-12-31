"""Chrome Native Messaging stdio process and bridge request correlator."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ...executors._private_fs import (
    acquire_file_lock,
    ensure_private_dir,
    open_private_lock,
    release_file_lock,
)
from .bridge import BridgeServer, default_web_state_dir
from .protocol import (
    CancelTurnMessage,
    PingMessage,
    RunTurnMessage,
    SiteStatusMessage,
    read_frame_sync,
    write_frame_sync,
)


class NativeBridgeHost:
    def __init__(self, state_dir: Path, stdin: Any = None, stdout: Any = None, *, force_tcp=False):
        self.state_dir = Path(state_dir)
        self.stdin = stdin if stdin is not None else sys.stdin.buffer
        self.stdout = stdout if stdout is not None else sys.stdout.buffer
        self.force_tcp = force_tcp
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._stdout_lock: asyncio.Lock | None = None
        self._host_lock = None
        self._server: BridgeServer | None = None
        self._pending: dict[str, tuple[asyncio.Future, Any, asyncio.Event, str, str]] = {}
        self._reader_thread: threading.Thread | None = None
        self._stopped = False
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True
        if self.loop is not None and self.queue is not None and not self.loop.is_closed():
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.queue.put_nowait, None)

    def _read_stdin(self) -> None:
        assert self.loop is not None and self.queue is not None
        try:
            while True:
                frame = read_frame_sync(self.stdin)
                self.loop.call_soon_threadsafe(self.queue.put_nowait, frame)
                if frame is None:
                    return
        except Exception:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, None)

    async def _write_chrome(self, frame: dict[str, Any]) -> None:
        assert self._stdout_lock is not None
        async with self._stdout_lock:
            await asyncio.to_thread(write_frame_sync, self.stdout, frame)

    async def _send_cancel_best_effort(self, req_id: str, site: str) -> None:
        with contextlib.suppress(Exception):
            await self._write_chrome(
                {
                    "id": f"cancel-{req_id}",
                    "type": "cancel_turn",
                    "target_id": req_id,
                    "site": site,
                }
            )

    async def _dispatch(self, req: dict[str, Any], send_event, client_closed) -> dict[str, Any]:
        req_id = str(req.get("id", "")) if isinstance(req.get("id"), str) else ""
        msg_type = req.get("type")
        try:
            if msg_type == "ping":
                outgoing = PingMessage.model_validate(req).model_dump()
            elif msg_type == "site_status":
                outgoing = SiteStatusMessage.model_validate(req).model_dump()
            elif msg_type == "run_turn":
                outgoing = RunTurnMessage.model_validate(req).model_dump()
            elif msg_type == "cancel_turn":
                outgoing = CancelTurnMessage.model_validate(req).model_dump()
            else:
                return {
                    "id": req_id,
                    "type": "turn_result",
                    "status": "error",
                    "error": "Unsupported request",
                }
        except ValidationError:
            return {
                "id": req_id,
                "type": "turn_result",
                "status": "error",
                "error": "Invalid request payload",
            }
        if self._stopped:
            return {
                "id": req_id,
                "type": "turn_result",
                "status": "site_unavailable",
                "error": "Chrome extension disconnected",
            }
        if not req_id or req_id in self._pending:
            return {
                "id": req_id,
                "type": "turn_result",
                "status": "error",
                "error": "Duplicate or empty request ID",
            }
        future = asyncio.get_running_loop().create_future()
        site = str(req.get("site", ""))
        self._pending[req_id] = (future, send_event, client_closed, site, req_id)
        if self._stopped:
            self._pending.pop(req_id, None)
            return {
                "id": req_id,
                "type": "turn_result",
                "status": "site_unavailable",
                "error": "Chrome extension disconnected",
            }
        closed_task: asyncio.Task[bool] | None = None
        sent_to_chrome = False
        cancel_sent = False
        try:
            await self._write_chrome(outgoing)
            sent_to_chrome = True
            closed_task = asyncio.create_task(client_closed.wait())
            done, _ = await asyncio.wait((future, closed_task), return_when=asyncio.FIRST_COMPLETED)
            if closed_task in done and client_closed.is_set() and not future.done():
                self._pending.pop(req_id, None)
                cancel_sent = True
                await self._send_cancel_best_effort(req_id, site)
                raise ConnectionError("bridge client disconnected")
            return future.result()
        finally:
            if closed_task is not None and not closed_task.done():
                closed_task.cancel()
            if closed_task is not None:
                with contextlib.suppress(BaseException):
                    await closed_task
            self._pending.pop(req_id, None)
            if (
                msg_type == "run_turn"
                and sent_to_chrome
                and not future.done()
                and not cancel_sent
                and not self._stopped
            ):
                task = asyncio.create_task(self._send_cancel_best_effort(req_id, site))
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue()
        self._stdout_lock = asyncio.Lock()
        ensure_private_dir(self.state_dir, 0o700)
        self._host_lock = open_private_lock(self.state_dir / "host.lock")
        try:
            acquire_file_lock(self._host_lock, non_blocking=True)
        except BaseException:
            self._host_lock.close()
            self._host_lock = None
            raise
        self._server = BridgeServer(self.state_dir, self._dispatch, force_tcp=self.force_tcp)
        try:
            await self._server.start()
        except BaseException:
            release_file_lock(self._host_lock)
            self._host_lock.close()
            self._host_lock = None
            raise
        self._reader_thread = threading.Thread(
            target=self._read_stdin, name="onechat-chrome-stdin", daemon=True
        )
        self._reader_thread.start()

    async def run(self) -> None:
        await self.start()
        assert self.queue is not None
        try:
            if not self._stop_requested:
                while (frame := await self.queue.get()) is not None:
                    req_id = str(frame.get("id", ""))
                    pending = self._pending.get(req_id)
                    if pending is None:
                        continue
                    future, send_event, client_closed, _site, _request_id = pending
                    if frame.get("type") == "progress":
                        if not client_closed.is_set():
                            with contextlib.suppress(ConnectionError, OSError):
                                await send_event(frame)
                    elif (
                        frame.get("type")
                        in (
                            "turn_result",
                            "pong",
                            "site_status_result",
                            "cancel_result",
                        )
                        and not future.done()
                    ):
                        future.set_result(frame)
        finally:
            await self._shutdown_shielded()

    async def _shutdown_shielded(self) -> None:
        cleanup = asyncio.create_task(self._chrome_disconnected())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _chrome_disconnected(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for future, _send_event, _closed, _site, req_id in list(self._pending.values()):
            if not future.done():
                future.set_result(
                    {
                        "id": req_id,
                        "type": "turn_result",
                        "status": "site_unavailable",
                        "error": "Chrome extension disconnected",
                    }
                )
        if self._server is not None:
            await self._server.close()
        if self._host_lock is not None:
            release_file_lock(self._host_lock)
            self._host_lock.close()
            self._host_lock = None

    async def close(self) -> None:
        self.request_stop()
        await self._chrome_disconnected()


async def run_native_host(state_dir: Path | None = None) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    host = NativeBridgeHost(state_dir or default_web_state_dir())
    loop = asyncio.get_running_loop()
    installed_sigs: list[int] = []
    if sys.platform != "win32":
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, host.request_stop)
                installed_sigs.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    try:
        await host.run()
    finally:
        for sig in installed_sigs:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)

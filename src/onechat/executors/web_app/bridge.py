"""Private local IPC server and client for the browser extension bridge."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
import socket
import stat
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ...contracts import WEB_APP_PROFILE_MODES
from ...executors._private_fs import (
    acquire_file_lock,
    check_posix_private_stat,
    ensure_private_dir,
    is_pid_alive,
    is_reparse_point_path,
    open_private_lock,
    release_file_lock,
    write_private_json_atomic,
)
from .protocol import (
    PROTOCOL_VERSION,
    BridgeInfo,
    RunTurnMessage,
    read_frame,
    write_frame,
)

Dispatch = Callable[
    [dict[str, Any], Callable[[dict[str, Any]], Awaitable[None]], asyncio.Event],
    Awaitable[dict[str, Any]],
]


def default_web_state_dir(home: Path | None = None) -> Path:
    override = os.environ.get("ONECHAT_WEB_BRIDGE_STATE")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ValueError("ONECHAT_WEB_BRIDGE_STATE must be an absolute path")
        return path
    if sys.platform == "win32":
        if home is not None:
            return home / "AppData" / "Local" / "onechat" / "web-bridge"
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "onechat" / "web-bridge"
    return (home or Path.home()) / ".onechat" / "web-bridge"


class BridgeServer:
    def __init__(
        self,
        state_dir: Path,
        dispatch: Dispatch,
        *,
        force_tcp: bool = False,
        handshake_timeout_s: float = 5.0,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.dispatch = dispatch
        self.force_tcp = force_tcp
        self.handshake_timeout_s = handshake_timeout_s
        self.server: asyncio.AbstractServer | None = None
        self._token: str | None = None
        self._owns_files = False
        self._owns_socket = False
        self._socket_path = self.state_dir / "bridge.sock"
        self._info: BridgeInfo | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._handlers: set[asyncio.Task[None]] = set()

    async def start(self) -> BridgeInfo:
        ensure_private_dir(self.state_dir, 0o700)
        owns_socket = False
        if sys.platform != "win32" and not self.force_tcp:
            if len(os.fsencode(str(self._socket_path))) < 100:
                if is_reparse_point_path(self._socket_path):
                    raise ValueError("refusing linked bridge socket")
                if self._socket_path.exists():
                    if not stat.S_ISSOCK(os.lstat(self._socket_path).st_mode):
                        raise ValueError("refusing non-socket bridge path")
                    self._socket_path.unlink()
                self.server = await asyncio.start_unix_server(
                    self._handle_client, self._socket_path
                )
                os.chmod(self._socket_path, 0o600)
                owns_socket = True
                info = BridgeInfo(
                    pid=os.getpid(), transport="unix", socket_path=str(self._socket_path)
                )
            else:
                info = await self._start_tcp()
        else:
            info = await self._start_tcp()
        try:
            write_private_json_atomic(self.state_dir / "bridge.json", info.model_dump())
        except BaseException:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
            if owns_socket:
                self._socket_path.unlink(missing_ok=True)
            raise
        self._info = info
        self._owns_files = True
        self._owns_socket = owns_socket
        return info

    async def _start_tcp(self) -> BridgeInfo:
        self._token = secrets.token_hex(32)
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        return BridgeInfo(
            pid=os.getpid(), transport="tcp", host="127.0.0.1", port=port, token=self._token
        )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        client_closed = asyncio.Event()
        current_id: str | None = None
        task: asyncio.Task[dict[str, Any]] | None = None
        disconnected: asyncio.Task[dict[str, Any] | None] | None = None
        current_handler = asyncio.current_task()
        if current_handler is not None:
            self._handlers.add(current_handler)
        self._writers.add(writer)

        async def send_event(event: dict[str, Any]) -> None:
            try:
                await write_frame(writer, event)
            except (BrokenPipeError, ConnectionResetError, OSError):
                client_closed.set()

        try:
            hello = await asyncio.wait_for(read_frame(reader), self.handshake_timeout_s)
            if hello is None:
                return
            valid = (
                hello is not None
                and hello.get("type") == "hello"
                and hello.get("protocol_version") == PROTOCOL_VERSION
            )
            if self._token is not None:
                raw_token = hello.get("token") if isinstance(hello, dict) else None
                valid = (
                    valid
                    and isinstance(raw_token, str)
                    and raw_token.isascii()
                    and hmac.compare_digest(raw_token, self._token)
                )
            if not valid:
                await write_frame(
                    writer, {"type": "hello_ack", "ok": False, "error": "unauthorized"}
                )
                return
            await write_frame(
                writer,
                {
                    "type": "hello_ack",
                    "ok": True,
                    "extension_connected": True,
                    "host_pid": os.getpid(),
                },
            )
            request = await asyncio.wait_for(read_frame(reader), self.handshake_timeout_s)
            if request is None:
                return
            current_id = str(request.get("id", ""))
            task = asyncio.create_task(self.dispatch(request, send_event, client_closed))
            disconnected = asyncio.create_task(read_frame(reader))
            done, _pending = await asyncio.wait(
                (task, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected in done:
                client_gone = False
                try:
                    client_gone = disconnected.result() is None
                except (ConnectionResetError, EOFError, OSError, ValueError):
                    client_gone = True
                client_closed.set()
                if not client_gone:
                    await send_event(
                        {
                            "id": current_id,
                            "type": "turn_result",
                            "status": "error",
                            "error": "unexpected extra frame on bridge connection",
                        }
                    )
                if not task.done():
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                return
            try:
                result = task.result()
                if not client_closed.is_set():
                    await send_event(result)
            except (BrokenPipeError, ConnectionResetError):
                client_closed.set()
            except Exception:
                if not client_closed.is_set():
                    await send_event(
                        {
                            "id": current_id,
                            "type": "turn_result",
                            "status": "error",
                            "error": "bridge dispatch failed",
                        }
                    )
        except (
            asyncio.IncompleteReadError,
            TimeoutError,
            EOFError,
            ConnectionResetError,
            OSError,
            ValueError,
        ):
            pass
        finally:
            client_closed.set()
            for pending in (disconnected, task):
                if pending is not None and not pending.done():
                    pending.cancel()
            for pending in (disconnected, task):
                if pending is not None:
                    with contextlib.suppress(BaseException):
                        await pending
            if current_handler is not None:
                self._handlers.discard(current_handler)
            self._writers.discard(writer)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
        pending_handlers = [h for h in self._handlers if not h.done()]
        if pending_handlers:
            with contextlib.suppress(Exception):
                await asyncio.wait(pending_handlers, timeout=0.5)
        for writer in list(self._writers):
            with contextlib.suppress(Exception):
                writer.close()
        if self.server is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.server.wait_closed(), timeout=2.0)
            self.server = None
        if self._owns_files:
            with contextlib.suppress(OSError):
                (self.state_dir / "bridge.json").unlink()
            if self._owns_socket:
                with contextlib.suppress(OSError):
                    self._socket_path.unlink()
                self._owns_socket = False
            self._owns_files = False


class BridgeClient:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)

    def _load_info(self) -> BridgeInfo:
        info_path = self.state_dir / "bridge.json"
        if is_reparse_point_path(self.state_dir) or is_reparse_point_path(info_path):
            raise ValueError("refusing linked bridge state")
        dir_st = os.lstat(self.state_dir)
        file_st = os.lstat(info_path)
        if not stat.S_ISDIR(dir_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
            raise ValueError("refusing non-regular bridge state")
        check_posix_private_stat(dir_st, "bridge state directory")
        check_posix_private_stat(file_st, "bridge metadata file")
        info = BridgeInfo.model_validate_json(info_path.read_text("utf-8"))
        if info.transport == "unix":
            raw_path = Path(info.socket_path or "")
            if is_reparse_point_path(raw_path):
                raise ValueError("refusing linked bridge socket")
            path = raw_path.resolve(strict=False)
            if not path.is_relative_to(self.state_dir.resolve(strict=False)):
                raise ValueError("bridge socket path is outside state directory")
            sock_st = os.lstat(raw_path)
            if not stat.S_ISSOCK(sock_st.st_mode):
                raise ValueError("refusing non-socket bridge path")
            check_posix_private_stat(sock_st, "bridge socket")
        return info

    async def _open_and_handshake(self):
        info = self._load_info()
        if info.transport == "unix":
            reader, writer = await asyncio.open_unix_connection(info.socket_path)
        else:
            reader, writer = await asyncio.open_connection(info.host, info.port)
        try:
            await write_frame(
                writer,
                {"type": "hello", "protocol_version": PROTOCOL_VERSION, "token": info.token or ""},
            )
            ack = await read_frame(reader)
            if not ack or ack.get("type") != "hello_ack" or ack.get("ok") is not True:
                raise ConnectionError("web bridge handshake failed")
        except BaseException:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            raise
        return reader, writer

    async def _connect(self, timeout_s: float):
        async with asyncio.timeout(max(0.0, float(timeout_s))):
            return await self._open_and_handshake()

    async def _request(
        self, payload: dict[str, Any], timeout_s: float, *, expected_type: str | None = None
    ) -> dict[str, Any]:
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(max(0.0, float(timeout_s))):
                reader, writer = await self._open_and_handshake()
                await write_frame(writer, payload)
                result = await read_frame(reader)
                if result is None:
                    raise ConnectionError("web bridge disconnected")
                if result.get("id") != payload.get("id"):
                    raise ValueError("bridge response id mismatch")
                if expected_type is not None and result.get("type") != expected_type:
                    raise ValueError(f"unexpected bridge response type: {result.get('type')!r}")
                return result
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def ping(self, timeout_s: float = 5) -> dict[str, Any]:
        return await self._request(
            {"id": secrets.token_hex(16), "type": "ping"}, timeout_s, expected_type="pong"
        )

    async def site_status(self, site: str, timeout_s: float = 5) -> dict[str, Any]:
        return await self._request(
            {"id": secrets.token_hex(16), "type": "site_status", "site": site},
            timeout_s,
            expected_type="site_status_result",
        )

    async def run_turn(
        self,
        msg: RunTurnMessage,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        timeout_s: float | None = None,
    ):
        total = max(0.0, float(timeout_s if timeout_s is not None else msg.timeout_s + 5))
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(total):
                reader, writer = await self._open_and_handshake()
                await write_frame(writer, msg.model_dump())
                while True:
                    frame = await read_frame(reader)
                    if frame is None:
                        raise ConnectionError("web bridge disconnected")
                    if frame.get("id") != msg.id:
                        raise ValueError("bridge frame id mismatch")
                    if frame.get("type") == "progress":
                        if on_progress:
                            on_progress(frame)
                    elif frame.get("type") == "turn_result":
                        from .protocol import TurnResultMessage

                        return TurnResultMessage.model_validate(frame)
                    else:
                        raise ValueError(f"unexpected bridge frame type: {frame.get('type')!r}")
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def cancel_turn(self, target_id: str, site: str, timeout_s: float = 5):
        return await self._request(
            {
                "id": secrets.token_hex(16),
                "type": "cancel_turn",
                "target_id": target_id,
                "site": site,
            },
            timeout_s,
            expected_type="cancel_result",
        )


def is_bridge_alive(state_dir: Path) -> bool:
    state_dir = Path(state_dir)
    try:
        if is_reparse_point_path(state_dir):
            return False
        dir_st = os.lstat(state_dir)
        if not stat.S_ISDIR(dir_st.st_mode):
            return False
        check_posix_private_stat(dir_st, "bridge state directory")
        info_path = state_dir / "bridge.json"
        if is_reparse_point_path(info_path):
            return False
        file_st = os.lstat(info_path)
        if not stat.S_ISREG(file_st.st_mode):
            return False
        check_posix_private_stat(file_st, "bridge metadata file")
        info = BridgeInfo.model_validate_json(info_path.read_text("utf-8"))
        if not is_pid_alive(info.pid):
            return False
        if info.transport == "tcp":
            with socket.create_connection((str(info.host), int(info.port)), timeout=0.25):
                return True
        sock_path = Path(info.socket_path or "")
        if not sock_path.resolve(strict=False).is_relative_to(state_dir.resolve(strict=False)):
            return False
        if is_reparse_point_path(sock_path):
            return False
        sock_st = os.lstat(sock_path)
        if not stat.S_ISSOCK(sock_st.st_mode):
            return False
        check_posix_private_stat(sock_st, "bridge socket")
        return True
    except (OSError, ValueError, json.JSONDecodeError):
        return False


@contextlib.contextmanager
def site_lock(state_dir: Path, site: str, *, non_blocking: bool = True):
    if site not in WEB_APP_PROFILE_MODES:
        raise ValueError("unknown web app profile")
    directory = ensure_private_dir(Path(state_dir), 0o700)
    handle = open_private_lock(directory / f"site-{site}.lock")
    try:
        acquire_file_lock(handle, non_blocking=non_blocking)
        yield handle
    finally:
        release_file_lock(handle)
        handle.close()

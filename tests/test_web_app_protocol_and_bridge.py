from __future__ import annotations

import asyncio
import io
import json
import os
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from onechat.executors._private_fs import (
    acquire_file_lock,
    ensure_private_dir,
    is_pid_alive,
    open_private_lock,
    paths_overlap,
    release_file_lock,
    write_private_json_atomic,
)
from onechat.executors.web_app.bridge import (
    BridgeClient,
    BridgeServer,
    is_bridge_alive,
    site_lock,
)
from onechat.executors.web_app.host import NativeBridgeHost
from onechat.executors.web_app.protocol import (
    MAX_NATIVE_FRAME_BYTES,
    MAX_WEB_PROMPT_CHARS,
    BridgeInfo,
    RunTurnMessage,
    TurnResultMessage,
    encode_frame,
    read_frame,
    read_frame_sync,
    validate_conversation_id,
    write_frame,
    write_frame_sync,
)


def test_private_fs_dir_lock_and_overlap(tmp_path):
    private = ensure_private_dir(tmp_path / "priv", 0o700)
    if os.name != "nt":
        assert stat.S_IMODE(private.stat().st_mode) == 0o700
    first = open_private_lock(private / "lock")
    second = open_private_lock(private / "lock")
    try:
        acquire_file_lock(first, non_blocking=True)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(second, non_blocking=True)
        release_file_lock(first)
        acquire_file_lock(second, non_blocking=True)
    finally:
        release_file_lock(second)
        first.close()
        second.close()
    assert paths_overlap(private, private)
    assert paths_overlap(private, private / "sub")
    assert not paths_overlap(private / "x", private / "y")
    assert is_pid_alive(os.getpid())
    assert not is_pid_alive(-1)
    assert not is_pid_alive(0)
    data = private / "state.json"
    write_private_json_atomic(data, {"a": 1})
    assert data.read_text() == '{"a":1}'
    if os.name != "nt":
        assert stat.S_IMODE(data.stat().st_mode) == 0o600
    linked = private / "linked.json"
    linked.symlink_to(data)
    with pytest.raises(ValueError):
        write_private_json_atomic(linked, {"a": 2})


def test_native_frame_roundtrip_and_unicode():
    payload = {"text": "سلام 🌙 **markdown**"}
    frame = encode_frame(payload)
    assert read_frame_sync(io.BytesIO(frame)) == payload

    class Writer:
        def __init__(self):
            self.data = bytearray()

        def write(self, data):
            self.data.extend(data)

        async def drain(self):
            pass

    async def exercise():
        writer = Writer()
        await write_frame(writer, payload)
        reader = asyncio.StreamReader()
        reader.feed_data(writer.data)
        reader.feed_eof()
        return await read_frame(reader)

    assert asyncio.run(exercise()) == payload
    out = io.BytesIO()
    write_frame_sync(out, payload)
    assert read_frame_sync(io.BytesIO(out.getvalue())) == payload


def test_native_frame_rejects_oversized_payload_without_body_read():
    with pytest.raises(ValueError):
        encode_frame({"text": "x" * MAX_NATIVE_FRAME_BYTES})
    with pytest.raises(ValueError):
        read_frame_sync(io.BytesIO((MAX_NATIVE_FRAME_BYTES + 1).to_bytes(4, "little")))


def test_native_frame_eof_returns_none_and_truncated_body_raises():
    assert read_frame_sync(io.BytesIO(b"")) is None
    with pytest.raises(EOFError):
        read_frame_sync(io.BytesIO((3).to_bytes(4, "little") + b"{}"))


def test_bridge_info_validation():
    BridgeInfo(transport="unix", socket_path="/tmp/onechat.sock", pid=os.getpid())
    BridgeInfo(transport="tcp", host="127.0.0.1", port=12345, token="a" * 64, pid=os.getpid())
    with pytest.raises(ValidationError):
        BridgeInfo(
            transport="unix", socket_path="/tmp/onechat.sock", token="a" * 64, pid=os.getpid()
        )
    with pytest.raises(ValidationError):
        BridgeInfo(transport="tcp", host="0.0.0.0", port=12345, token="a" * 64, pid=os.getpid())
    with pytest.raises(ValidationError):
        BridgeInfo(transport="tcp", host="127.0.0.1", port=12345, token="bad", pid=os.getpid())


def test_protocol_models_forbid_extra_and_validate_statuses():
    statuses = (
        "ok",
        "auth_required",
        "quota_exceeded",
        "stale_conversation",
        "prompt_too_large",
        "site_unavailable",
        "timeout",
        "cancelled",
        "error",
    )
    for status in statuses:
        TurnResultMessage(id="x", type="turn_result", status=status)
    for fields in (
        {"id": "x", "type": "turn_result", "status": "unknown"},
        {"id": "x", "type": "turn_result", "status": "error", "retry_after_s": -1},
        {"id": "x", "type": "turn_result", "status": "error", "extra": True},
    ):
        with pytest.raises(ValidationError):
            TurnResultMessage(**fields)
    RunTurnMessage(
        id="x", type="run_turn", site="grok_web", mode="default", prompt="hello", timeout_s=1
    )
    for prompt, timeout in (
        (" ", 1),
        ("x" * (MAX_WEB_PROMPT_CHARS + 1), 1),
        ("ok", 0),
        ("ok", 1801),
    ):
        with pytest.raises(ValidationError):
            RunTurnMessage(
                id="x",
                type="run_turn",
                site="grok_web",
                mode="default",
                prompt=prompt,
                timeout_s=timeout,
            )
    with pytest.raises(ValidationError):
        RunTurnMessage(
            id="x", type="run_turn", site="invalid", mode="default", prompt="hello", timeout_s=1
        )
    assert validate_conversation_id("grok_web", "c/abc_1") == "c/abc_1"
    assert validate_conversation_id("grok_web", "chat/abc-1") == "chat/abc-1"
    assert validate_conversation_id("chatgpt_web", "12345678-abcd") == "12345678-abcd"
    for site, conv_id in (
        ("grok_web", "bad"),
        ("chatgpt_web", "short"),
        ("perplexity_web", "bad slug!"),
        ("deepseek_web", "short"),
    ):
        with pytest.raises(ValueError):
            validate_conversation_id(site, conv_id)


@pytest.mark.skipif(os.name == "nt", reason="Unix socket permissions are POSIX-specific")
def test_bridge_unix_socket_roundtrip_and_progress(tmp_path):
    import shutil
    import tempfile

    short_dir = Path(tempfile.mkdtemp(prefix="ocw-", dir="/tmp"))

    async def dispatch(req, send_event, client_closed):
        if req["type"] == "ping":
            return {"id": req["id"], "type": "pong", "ok": True}
        await send_event(
            {"id": req["id"], "type": "progress", "stage": "working", "message": "one"}
        )
        return {"id": req["id"], "type": "turn_result", "status": "ok", "text": "done"}

    async def exercise():
        server = BridgeServer(short_dir, dispatch)
        await server.start()
        try:
            info = json.loads((short_dir / "bridge.json").read_text())
            assert stat.S_IMODE(short_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE((short_dir / "bridge.json").stat().st_mode) == 0o600
            assert stat.S_IMODE((short_dir / "bridge.sock").stat().st_mode) == 0o600
            assert info["transport"] == "unix" and is_bridge_alive(short_dir)
            client = BridgeClient(short_dir)
            assert (await client.ping())["type"] == "pong"
            events = []
            result = await client.run_turn(
                RunTurnMessage(id="r", site="grok_web", mode="default", prompt="hi", timeout_s=10),
                on_progress=events.append,
            )
            assert result.status == "ok" and [event["message"] for event in events] == ["one"]
        finally:
            await server.close()
        assert not (short_dir / "bridge.json").exists()
        assert not (short_dir / "bridge.sock").exists()
        assert not is_bridge_alive(short_dir)

    try:
        asyncio.run(exercise())
    finally:
        shutil.rmtree(short_dir, ignore_errors=True)


def test_bridge_long_unix_path_falls_back_to_tcp_and_reports_alive(tmp_path):
    long_dir = tmp_path / ("long" * 30) / "nested"

    async def dispatch(req, send_event, client_closed):
        return {"id": req["id"], "type": "pong", "ok": True}

    async def exercise():
        server = BridgeServer(long_dir, dispatch)
        await server.start()
        try:
            info = json.loads((long_dir / "bridge.json").read_text())
            assert info["transport"] == "tcp" and info["host"] == "127.0.0.1"
            assert info["port"] > 0 and len(info["token"]) == 64
            assert is_bridge_alive(long_dir)
        finally:
            await server.close()

    asyncio.run(exercise())


def test_bridge_tcp_token_auth_rejects_bad_token(tmp_path):
    async def dispatch(req, send_event, client_closed):
        return {"id": req["id"], "type": "pong", "ok": True}

    async def exercise():
        state = tmp_path / "wb_tcp"
        server = BridgeServer(state, dispatch, force_tcp=True)
        await server.start()
        try:
            info = BridgeInfo.model_validate_json((state / "bridge.json").read_text())
            reader, writer = await asyncio.open_connection(info.host, info.port)
            await write_frame(writer, {"type": "hello", "protocol_version": 1, "token": "x" * 64})
            assert (await read_frame(reader))["ok"] is False
            writer.close()
            await writer.wait_closed()
            assert (await BridgeClient(state).ping())["type"] == "pong"
        finally:
            await server.close()

    asyncio.run(exercise())


def test_bridge_is_alive_false_on_stale_pid_symlink_or_bad_target(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "bridge.json").write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "pid": 99999999,
                "transport": "tcp",
                "socket_path": None,
                "host": "127.0.0.1",
                "port": 12345,
                "token": "a" * 64,
            }
        )
    )
    assert not is_bridge_alive(state)
    (state / "bridge.json").unlink()
    (state / "bridge.json").symlink_to(tmp_path / "missing")
    assert not is_bridge_alive(state)


def test_bridge_is_alive_rejects_symlinked_state_and_unsafe_targets(tmp_path):
    import shutil
    import socket
    import tempfile

    base_dir = "/tmp" if os.name != "nt" else None
    real = Path(tempfile.mkdtemp(prefix="ocw-", dir=base_dir))
    outside = real.parent / "outside.sock"
    try:
        (real / "bridge.json").write_text(
            json.dumps(
                {
                    "protocol_version": 1,
                    "pid": os.getpid(),
                    "transport": "tcp",
                    "socket_path": None,
                    "host": "0.0.0.0",
                    "port": 1234,
                    "token": "a" * 64,
                }
            )
        )
        assert not is_bridge_alive(real)
        (real / "bridge.json").write_text(
            json.dumps(
                {
                    "protocol_version": 1,
                    "pid": os.getpid(),
                    "transport": "unix",
                    "socket_path": str(outside),
                    "host": None,
                    "port": None,
                    "token": None,
                }
            )
        )
        assert not is_bridge_alive(real)
        if os.name != "nt":
            alias = tmp_path / "alias"
            alias.symlink_to(real, target_is_directory=True)
            assert not is_bridge_alive(alias)
        if hasattr(socket, "AF_UNIX"):
            sock_path = real / "bridge.sock"
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            (real / "bridge.json").write_text(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "pid": os.getpid(),
                        "transport": "unix",
                        "socket_path": str(sock_path),
                        "host": None,
                        "port": None,
                        "token": None,
                    }
                )
            )
            # Insecure 0o644 metadata must be rejected on POSIX (P1-07)
            os.chmod(real / "bridge.json", 0o644)
            assert not is_bridge_alive(real)
            with pytest.raises(ValueError, match="insecure"):
                BridgeClient(real)._load_info()
            os.chmod(real / "bridge.json", 0o600)
            assert is_bridge_alive(real)
            os.chmod(real, 0o755)
            assert not is_bridge_alive(real)
            os.chmod(real, 0o700)
            sock_path.unlink()
            sock_path.symlink_to(outside)
            assert not is_bridge_alive(real)
            listener.close()
    finally:
        shutil.rmtree(real, ignore_errors=True)


def test_site_lock_serializes_same_site_not_other_site(tmp_path):
    first = site_lock(tmp_path, "grok_web")
    second = site_lock(tmp_path, "grok_web")
    other = site_lock(tmp_path, "chatgpt_web")
    first.__enter__()
    try:
        with pytest.raises(BlockingIOError):
            second.__enter__()
        other.__enter__()
        other.__exit__(None, None, None)
    finally:
        first.__exit__(None, None, None)


def test_native_host_cleans_bridge_files_on_chrome_eof(tmp_path):
    async def exercise():
        host = NativeBridgeHost(
            tmp_path / "host", stdin=io.BytesIO(), stdout=io.BytesIO(), force_tcp=True
        )
        await host.run()
        assert not (tmp_path / "host" / "bridge.json").exists()

    asyncio.run(exercise())


class _FramePipe:
    def __init__(self):
        import threading

        self._condition = threading.Condition()
        self._buffer = bytearray()
        self.closed = False

    def feed(self, data):
        with self._condition:
            self._buffer.extend(data)
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self.closed = True
            self._condition.notify_all()

    def read(self, size=-1):
        with self._condition:
            while not self._buffer and not self.closed:
                self._condition.wait()
            if not self._buffer:
                return b""
            count = len(self._buffer) if size < 0 else min(size, len(self._buffer))
            result = bytes(self._buffer[:count])
            del self._buffer[:count]
            return result


class _QueueWriter:
    def __init__(self):
        import queue

        self.frames = queue.Queue()

    def write(self, data):
        self.frames.put(bytes(data))
        return len(data)

    def flush(self):
        pass


async def _next_chrome_frame(output):
    import asyncio

    frame_bytes = await asyncio.to_thread(output.frames.get, True, 2)
    return read_frame_sync(io.BytesIO(frame_bytes))


def test_native_host_bridges_run_turn_with_progress(tmp_path):
    import asyncio

    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        for _ in range(100):
            if (tmp_path / "host" / "bridge.json").exists():
                break
            await asyncio.sleep(0.01)
        events = []
        client_task = asyncio.create_task(
            BridgeClient(tmp_path / "host").run_turn(
                RunTurnMessage(
                    id="A", site="grok_web", mode="default", prompt="hello", timeout_s=10
                ),
                on_progress=events.append,
            )
        )
        request = await _next_chrome_frame(stdout)
        stdin.feed(
            encode_frame(
                {"id": request["id"], "type": "progress", "stage": "working", "message": "one"}
            )
        )
        stdin.feed(
            encode_frame(
                {"id": request["id"], "type": "progress", "stage": "working", "message": "two"}
            )
        )
        stdin.feed(
            encode_frame(
                {"id": request["id"], "type": "turn_result", "status": "ok", "text": "done"}
            )
        )
        result = await client_task
        assert result.text == "done" and len(events) == 2
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_native_host_fails_inflight_requests_on_chrome_disconnect(tmp_path):
    import asyncio

    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (tmp_path / "host" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        client_task = asyncio.create_task(
            BridgeClient(tmp_path / "host").run_turn(
                RunTurnMessage(
                    id="A", site="grok_web", mode="default", prompt="hello", timeout_s=10
                )
            )
        )
        await _next_chrome_frame(stdout)
        stdin.close()
        result = await asyncio.wait_for(client_task, 2)
        assert (
            result.status == "site_unavailable" and result.error == "Chrome extension disconnected"
        )
        await host_task
        assert not (tmp_path / "host" / "bridge.json").exists()

    asyncio.run(exercise())


def test_native_host_handles_two_concurrent_different_sites(tmp_path):
    import asyncio

    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (tmp_path / "host" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        client = BridgeClient(tmp_path / "host")
        first = asyncio.create_task(
            client.run_turn(
                RunTurnMessage(id="A", site="grok_web", mode="default", prompt="a", timeout_s=10)
            )
        )
        second = asyncio.create_task(
            client.run_turn(
                RunTurnMessage(
                    id="B", site="perplexity_web", mode="default", prompt="b", timeout_s=10
                )
            )
        )
        requests = [await _next_chrome_frame(stdout), await _next_chrome_frame(stdout)]
        for request in reversed(requests):
            stdin.feed(
                encode_frame(
                    {
                        "id": request["id"],
                        "type": "turn_result",
                        "status": "ok",
                        "text": request["id"],
                    }
                )
            )
        results = await asyncio.gather(first, second)
        assert {r.text for r in results} == {"A", "B"}
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_native_host_handles_client_disconnect_without_crashing(tmp_path):
    import asyncio

    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (tmp_path / "host" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        client = BridgeClient(tmp_path / "host")
        pending = asyncio.create_task(
            client.run_turn(
                RunTurnMessage(id="A", site="grok_web", mode="default", prompt="a", timeout_s=10)
            )
        )
        request = await _next_chrome_frame(stdout)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        cancel = await _next_chrome_frame(stdout)
        assert cancel["type"] == "cancel_turn" and cancel["target_id"] == request["id"]
        ping_task = asyncio.create_task(client.ping())
        ping = await _next_chrome_frame(stdout)
        stdin.feed(
            encode_frame(
                {
                    "id": ping["id"],
                    "type": "pong",
                    "ok": True,
                    "extension_version": "test",
                    "sites": [],
                }
            )
        )
        assert (await ping_task)["type"] == "pong"
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_native_host_second_instance_respects_host_lock(tmp_path):
    import asyncio

    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        first = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        await first.start()
        bridge_info = (tmp_path / "host" / "bridge.json").read_bytes()
        second = NativeBridgeHost(
            tmp_path / "host", stdin=_FramePipe(), stdout=_QueueWriter(), force_tcp=True
        )
        with pytest.raises(BlockingIOError):
            await second.start()
        assert (tmp_path / "host" / "bridge.json").read_bytes() == bridge_info
        await first.close()
        stdin.close()

    asyncio.run(exercise())


def test_win_compat_restores_open_windows_private_lock_and_non_cm_identity():
    import ctypes
    from types import SimpleNamespace

    from onechat.executors.gemini_desktop import win_compat

    assert callable(win_compat._open_windows_private_lock)

    def fake_get_info(_handle, ptr):
        info = ptr._obj
        info.nNumberOfLinks = 1
        info.dwVolumeSerialNumber = 42
        info.nFileIndexHigh = 1
        info.nFileIndexLow = 7
        return 1

    fake_dll = SimpleNamespace(
        GetFileInformationByHandle=SimpleNamespace(side_effect=fake_get_info)
    )
    fake_dll.GetFileInformationByHandle = fake_get_info

    # Wrap so attribute assignment (argtypes/restype) works cleanly
    class _Fn:
        def __call__(self, h, ptr):
            return fake_get_info(h, ptr)

    fake_dll.GetFileInformationByHandle = _Fn()
    assert win_compat._windows_handle_identity(fake_dll, ctypes.c_void_p(1)) == (
        1,
        (42, (1 << 32) | 7),
    )


def test_bridge_server_handles_client_disconnect_exception_cleanly(tmp_path):
    async def exercise():
        closed_seen = asyncio.Event()

        async def dispatch(req, send_event, client_closed):
            if req["type"] == "ping":
                return {"id": req["id"], "type": "pong", "ok": True}
            await client_closed.wait()
            closed_seen.set()
            raise ConnectionError("gone")

        state = tmp_path / "wb_exc"
        server = BridgeServer(state, dispatch, force_tcp=True)
        await server.start()
        try:
            info = BridgeInfo.model_validate_json((state / "bridge.json").read_text())
            reader, writer = await asyncio.open_connection(info.host, info.port)
            await write_frame(writer, {"type": "hello", "protocol_version": 1, "token": info.token})
            assert (await read_frame(reader))["ok"] is True
            await write_frame(
                writer,
                {
                    "id": "r1",
                    "type": "run_turn",
                    "site": "grok_web",
                    "mode": "default",
                    "prompt": "hi",
                    "timeout_s": 10,
                },
            )
            await asyncio.sleep(0.02)
            # Send an invalid oversized frame header so read_frame raises ValueError.
            writer.write((MAX_NATIVE_FRAME_BYTES + 5).to_bytes(4, "little"))
            await writer.drain()
            await asyncio.wait_for(closed_seen.wait(), timeout=2)
            writer.close()
            await writer.wait_closed()
            assert (await BridgeClient(state).ping())["type"] == "pong"
        finally:
            await server.close()

    asyncio.run(exercise())


def test_bridge_client_enforces_wall_clock_deadline_and_rejects_bad_frame(tmp_path):
    async def dispatch_progress_forever(req, send_event, client_closed):
        while not client_closed.is_set():
            await send_event(
                {"id": req["id"], "type": "progress", "stage": "working", "message": "tick"}
            )
            await asyncio.sleep(0.03)
        return {"id": req["id"], "type": "turn_result", "status": "cancelled"}

    async def exercise_deadline():
        state = tmp_path / "wb_deadline"
        server = BridgeServer(state, dispatch_progress_forever, force_tcp=True)
        await server.start()
        try:
            client = BridgeClient(state)
            with pytest.raises(TimeoutError):
                await client.run_turn(
                    RunTurnMessage(
                        id="d1", site="grok_web", mode="default", prompt="hi", timeout_s=10
                    ),
                    timeout_s=0.15,
                )
        finally:
            await server.close()

    async def dispatch_bad_frame(req, send_event, client_closed):
        return {"id": req["id"], "type": "unexpected_kind"}

    async def exercise_bad_frame():
        state = tmp_path / "wb_bad"
        server = BridgeServer(state, dispatch_bad_frame, force_tcp=True)
        await server.start()
        try:
            with pytest.raises(ValueError, match="unexpected bridge frame"):
                await BridgeClient(state).run_turn(
                    RunTurnMessage(
                        id="b1", site="grok_web", mode="default", prompt="hi", timeout_s=10
                    ),
                    timeout_s=2,
                )
        finally:
            await server.close()

    asyncio.run(exercise_deadline())
    asyncio.run(exercise_bad_frame())


def test_bridge_server_times_out_stalled_handshake_and_closes_cleanly(tmp_path):
    async def dispatch(req, send_event, client_closed):
        return {"id": req["id"], "type": "pong", "ok": True}

    async def exercise():
        state = tmp_path / "wb_stall"
        server = BridgeServer(state, dispatch, force_tcp=True, handshake_timeout_s=0.15)
        await server.start()
        info = BridgeInfo.model_validate_json((state / "bridge.json").read_text())
        reader, writer = await asyncio.open_connection(info.host, info.port)
        # Never send hello; server must close the connection after handshake_timeout_s
        eof = await asyncio.wait_for(reader.read(16), timeout=1.0)
        assert eof == b""
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(server.close(), timeout=1.0)

    asyncio.run(exercise())


def test_native_host_rejects_duplicate_inflight_request_id(tmp_path):
    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (tmp_path / "host" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        client = BridgeClient(tmp_path / "host")
        msg = RunTurnMessage(id="DUP", site="grok_web", mode="default", prompt="a", timeout_s=10)
        first = asyncio.create_task(client.run_turn(msg))
        await _next_chrome_frame(stdout)
        dup = await client.run_turn(msg, timeout_s=2)
        assert dup.status == "error" and "Duplicate" in (dup.error or "")
        stdin.feed(encode_frame({"id": "DUP", "type": "turn_result", "status": "ok", "text": "ok"}))
        assert (await first).text == "ok"
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_default_web_state_dir_respects_explicit_home_on_windows(tmp_path, monkeypatch):
    from onechat.executors.web_app.bridge import default_web_state_dir

    monkeypatch.setattr("onechat.executors.web_app.bridge.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\ShouldNotUse")
    resolved = default_web_state_dir(home=tmp_path)
    assert resolved == tmp_path / "AppData" / "Local" / "onechat" / "web-bridge"
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert default_web_state_dir().name == "web-bridge"


def test_bridge_rejects_non_ascii_token_and_host_validates_run_turn(tmp_path):
    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host", stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (tmp_path / "host" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        info = BridgeInfo.model_validate_json((tmp_path / "host" / "bridge.json").read_text())
        # Non-ASCII token must yield clean unauthorized hello_ack, not TypeError (P2-04)
        reader, writer = await asyncio.open_connection(info.host, info.port)
        await write_frame(writer, {"type": "hello", "protocol_version": 1, "token": "تست" * 20})
        ack = await read_frame(reader)
        assert ack is not None and ack["ok"] is False
        writer.close()
        await writer.wait_closed()

        # Invalid run_turn payload must be rejected at host boundary before Chrome (P2-04)
        reader2, writer2 = await asyncio.open_connection(info.host, info.port)
        await write_frame(writer2, {"type": "hello", "protocol_version": 1, "token": info.token})
        assert (await read_frame(reader2))["ok"] is True
        await write_frame(
            writer2,
            {
                "id": "bad1",
                "type": "run_turn",
                "site": "unknown_site",
                "mode": "default",
                "prompt": "hi",
                "timeout_s": 10,
            },
        )
        err = await read_frame(reader2)
        assert err["status"] == "error" and "Invalid request" in err["error"]
        writer2.close()
        await writer2.wait_closed()
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_windows_nonblocking_lock_eacces_normalizes_to_blocking_io(tmp_path):
    import errno as _errno
    from types import SimpleNamespace

    lock_file = open_private_lock(tmp_path / "win.lock")
    try:

        def fake_locking(_fd, _mode, _nbytes):
            raise PermissionError(_errno.EACCES, "Permission denied")

        fake_msvcrt = SimpleNamespace(LK_NBLCK=2, LK_LOCK=1, locking=fake_locking)
        with pytest.raises(BlockingIOError):
            acquire_file_lock(lock_file, non_blocking=True, is_windows=True, msvcrt_mod=fake_msvcrt)
    finally:
        lock_file.close()


def test_bridge_tcp_close_does_not_unlink_existing_socket_file(tmp_path):
    async def dispatch(req, send_event, client_closed):
        return {"id": req["id"], "type": "pong", "ok": True}

    async def exercise():
        state = tmp_path / "wb_tcp_keep_sock"
        state.mkdir()
        sentinel_sock = state / "bridge.sock"
        sentinel_sock.write_text("do-not-delete", encoding="utf-8")
        server = BridgeServer(state, dispatch, force_tcp=True)
        await server.start()
        try:
            assert (await BridgeClient(state).ping())["type"] == "pong"
        finally:
            await server.close()
        assert sentinel_sock.exists()
        assert sentinel_sock.read_text(encoding="utf-8") == "do-not-delete"

    asyncio.run(exercise())


def test_bridge_client_timeout_covers_slow_write_without_unawaited_warning(tmp_path, monkeypatch):
    import warnings

    async def slow_write(_writer, _payload):
        await asyncio.sleep(0.2)

    async def dispatch(req, send_event, client_closed):
        return {"id": req["id"], "type": "pong", "ok": True}

    async def exercise():
        state = tmp_path / "wb_slow_write"
        server = BridgeServer(state, dispatch, force_tcp=True)
        await server.start()
        try:
            monkeypatch.setattr("onechat.executors.web_app.bridge.write_frame", slow_write)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                with pytest.raises(TimeoutError):
                    await BridgeClient(state).ping(timeout_s=0.03)
            unawaited = [w for w in caught if "never awaited" in str(w.message)]
            assert unawaited == []
        finally:
            await server.close()

    asyncio.run(exercise())


def test_native_host_close_wakes_run_loop_without_stdin_eof(tmp_path):
    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        host = NativeBridgeHost(tmp_path / "host_close", stdin=stdin, stdout=stdout, force_tcp=True)
        run_task = asyncio.create_task(host.run())
        while not (tmp_path / "host_close" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        await host.close()
        await asyncio.wait_for(run_task, timeout=1.5)
        assert not (tmp_path / "host_close" / "bridge.json").exists()

    asyncio.run(exercise())


def test_bridge_server_rejects_unexpected_extra_frame_cleanly(tmp_path):
    async def exercise():
        closed_seen = asyncio.Event()

        async def dispatch(req, send_event, client_closed):
            await client_closed.wait()
            closed_seen.set()
            return {"id": req["id"], "type": "turn_result", "status": "cancelled"}

        state = tmp_path / "wb_extra"
        server = BridgeServer(state, dispatch, force_tcp=True)
        await server.start()
        try:
            info = BridgeInfo.model_validate_json((state / "bridge.json").read_text())
            reader, writer = await asyncio.open_connection(info.host, info.port)
            await write_frame(writer, {"type": "hello", "protocol_version": 1, "token": info.token})
            assert (await read_frame(reader))["ok"] is True
            await write_frame(
                writer,
                {
                    "id": "r1",
                    "type": "run_turn",
                    "site": "grok_web",
                    "mode": "default",
                    "prompt": "hi",
                    "timeout_s": 10,
                },
            )
            await asyncio.sleep(0.02)
            await write_frame(writer, {"id": "r2", "type": "ping"})
            reply = await asyncio.wait_for(read_frame(reader), timeout=2)
            assert reply is not None and reply["status"] == "error"
            assert "unexpected extra frame" in reply["error"]
            await asyncio.wait_for(closed_seen.wait(), timeout=2)
            writer.close()
            await writer.wait_closed()
        finally:
            await server.close()

    asyncio.run(exercise())


def test_protocol_bounds_metadata_fields():
    from pydantic import ValidationError

    from onechat.executors.web_app.protocol import ProgressMessage, TurnResultMessage

    with pytest.raises(ValidationError):
        TurnResultMessage(id="1", status="ok", observed_model="m" * 300)
    with pytest.raises(ValidationError):
        TurnResultMessage(id="1", status="ok", conversation_id="c" * 300)
    with pytest.raises(ValidationError):
        TurnResultMessage(id="1", status="error", error="e" * 2100)
    with pytest.raises(ValidationError):
        ProgressMessage(id="1", stage="s" * 100, message="ok")
    with pytest.raises(ValidationError):
        ProgressMessage(id="1", stage="working", message="m" * 1100)


def test_bridge_client_closes_writer_on_handshake_timeout(tmp_path, monkeypatch):
    from onechat.executors.web_app import bridge as bridge_mod

    closed = {"close": False, "wait_closed": False}

    class FakeWriter:
        def write(self, data):
            pass

        async def drain(self):
            pass

        def close(self):
            closed["close"] = True

        async def wait_closed(self):
            closed["wait_closed"] = True

    class HangingReader:
        async def readexactly(self, n):
            await asyncio.sleep(5)
            return b""

    async def exercise():
        state = tmp_path / "wb_close"
        state.mkdir(mode=0o700)
        info = BridgeInfo(
            pid=os.getpid(),
            transport="tcp",
            host="127.0.0.1",
            port=54321,
            token="a" * 64,
            protocol_version=1,
        )
        info_path = state / "bridge.json"
        info_path.write_text(info.model_dump_json(), encoding="utf-8")
        if os.name != "nt":
            os.chmod(info_path, 0o600)

        async def fake_open_connection(_host, _port):
            return HangingReader(), FakeWriter()

        monkeypatch.setattr(bridge_mod.asyncio, "open_connection", fake_open_connection)
        with pytest.raises(TimeoutError):
            await BridgeClient(state)._connect(0.05)
        assert closed["close"] and closed["wait_closed"]

    asyncio.run(exercise())


def test_native_host_request_stop_and_stopped_dispatch(tmp_path):
    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        state = tmp_path / "host_stop"
        host = NativeBridgeHost(state, stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (state / "bridge.json").exists():
            await asyncio.sleep(0.01)
        host.request_stop()
        await asyncio.wait_for(host_task, timeout=2.0)
        assert not (state / "bridge.json").exists()
        # Dispatching after stop fails closed with site_unavailable instead of hanging
        closed_evt = asyncio.Event()
        res = await host._dispatch({"id": "after", "type": "ping"}, lambda _f: None, closed_evt)
        assert res["status"] == "site_unavailable"

    asyncio.run(exercise())


def test_windows_nonblocking_lock_edeadlk_and_eagain_normalize(tmp_path):
    import errno as _errno
    from types import SimpleNamespace

    lock_file = open_private_lock(tmp_path / "win2.lock")
    try:
        for err_code in (_errno.EDEADLK, _errno.EAGAIN):

            def fake_locking(_fd, _mode, _nbytes, code=err_code):
                raise OSError(code, "lock busy")

            fake_msvcrt = SimpleNamespace(LK_NBLCK=2, LK_LOCK=1, locking=fake_locking)
            with pytest.raises(BlockingIOError):
                acquire_file_lock(
                    lock_file, non_blocking=True, is_windows=True, msvcrt_mod=fake_msvcrt
                )
    finally:
        lock_file.close()


def test_native_host_dispatch_cancel_still_sends_cancel_turn(tmp_path):
    async def exercise():
        stdin, stdout = _FramePipe(), _QueueWriter()
        state = tmp_path / "host_cancel_race"
        host = NativeBridgeHost(state, stdin=stdin, stdout=stdout, force_tcp=True)
        host_task = asyncio.create_task(host.run())
        while not (state / "bridge.json").exists():
            await asyncio.sleep(0.01)
        closed_evt = asyncio.Event()
        req = {
            "id": "race-1",
            "type": "run_turn",
            "site": "grok_web",
            "mode": "default",
            "prompt": "hi",
            "timeout_s": 10,
        }
        disp = asyncio.create_task(host._dispatch(req, lambda _f: None, closed_evt))
        first = await _next_chrome_frame(stdout)
        assert first["type"] == "run_turn" and first["id"] == "race-1"
        disp.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disp
        cancel_frame = await _next_chrome_frame(stdout)
        assert cancel_frame["type"] == "cancel_turn"
        assert cancel_frame["target_id"] == "race-1"
        stdin.close()
        await host_task

    asyncio.run(exercise())


def test_c6_tcp_is_bridge_alive_false_when_listener_closed(tmp_path):
    import socket

    state = tmp_path / "wb_dead_tcp"
    state.mkdir()
    os.chmod(state, 0o700)
    # Grab an unused loopback port and close it immediately
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    meta = state / "bridge.json"
    meta.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "pid": os.getpid(),
                "transport": "tcp",
                "socket_path": None,
                "host": "127.0.0.1",
                "port": dead_port,
                "token": "a" * 64,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(meta, 0o600)
    assert not is_bridge_alive(state)


def test_c7_open_windows_private_lock_handles_failed_open_osfhandle(tmp_path):
    import ctypes

    from onechat.executors._private_fs import open_windows_private_lock

    closed: list[int] = []

    class _Fn:
        def __init__(self, fn):
            self._fn = fn

        def __call__(self, *args):
            return self._fn(*args)

    class FakeK32:
        CreateFileW = _Fn(lambda *_a: 777)
        GetFileInformationByHandleEx = _Fn(lambda _h, _cls, info, _sz: 1)
        GetFileInformationByHandle = _Fn(
            lambda _h, ptr: setattr(ptr._obj, "nNumberOfLinks", 1) or 1
        )
        CloseHandle = _Fn(lambda h: closed.append(h) or 1)

    class FakeCtypes:
        Structure = ctypes.Structure
        c_int = ctypes.c_int
        c_void_p = ctypes.c_void_p
        WinError = OSError
        POINTER = staticmethod(ctypes.POINTER)
        byref = staticmethod(ctypes.byref)
        sizeof = staticmethod(ctypes.sizeof)
        get_last_error = staticmethod(lambda: 5)

        @staticmethod
        def WinDLL(_name, **_kw):
            return FakeK32()

    class BadMsvcrt:
        @staticmethod
        def open_osfhandle(_handle, _flags):
            return -1

    with pytest.raises(OSError, match="open_osfhandle failed"):
        open_windows_private_lock(tmp_path / "x.lock", ctypes_mod=FakeCtypes, msvcrt_mod=BadMsvcrt)
    assert closed == [777]


def test_c5_host_write_chrome_runs_off_event_loop(tmp_path):
    import threading

    write_threads: list[int] = []
    main_tid = threading.get_ident()

    class ThreadRecordingWriter(_QueueWriter):
        def write(self, data: bytes) -> int:
            write_threads.append(threading.get_ident())
            return super().write(data)

    async def exercise():
        stdin, stdout = _FramePipe(), ThreadRecordingWriter()
        host = NativeBridgeHost(tmp_path / "host_thr", stdin=stdin, stdout=stdout, force_tcp=True)
        run_task = asyncio.create_task(host.run())
        while not (tmp_path / "host_thr" / "bridge.json").exists():
            await asyncio.sleep(0.01)
        await host._write_chrome({"id": "t1", "type": "ping"})
        await host.close()
        await asyncio.wait_for(run_task, timeout=1.5)

    asyncio.run(exercise())
    assert write_threads and all(tid != main_tid for tid in write_threads)

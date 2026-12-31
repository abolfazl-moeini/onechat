"""Unit tests for the cross-platform GeminiDesktopExecutor (macOS AX & Windows UIA)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from pydantic import ValidationError

from onechat.contracts import Capability, CostClass, ExecutorSpec, Stop, Tier, TurnRequest
from onechat.executors import GeminiDesktopExecutor, build_executor
from onechat.executors.gemini_desktop import helper as gd_helper
from onechat.executors.gemini_desktop import ipc as gd_ipc
from onechat.executors.gemini_desktop import win_compat
from onechat.executors.gemini_desktop.helper import HelperResult


def _desktop_spec(**overrides: Any) -> ExecutorSpec:
    data: dict[str, Any] = {
        "id": "gemini-desktop",
        "kind": "gemini_desktop",
        "model": "neon",
        "tier": Tier.HIGH,
        "capabilities": frozenset({Capability.CHAT, Capability.CODE}),
        "cost": CostClass.SUBSCRIPTION,
        "family": "google",
    }
    data.update(overrides)
    return ExecutorSpec(**data)


class FakeDesktopHelper:
    """Scripted stand-in for NativeHelperClient supporting result file side-effects."""

    def __init__(self, responses: list[HelperResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        self._responses = list(responses or [])
        self.on_send: Any = None
        self.is_available = True

    def available(self) -> bool:
        return self.is_available

    async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
        self.calls.append(list(args))
        if args and args[0] == "send" and self.on_send is not None:
            self.on_send(args)
        if self._responses:
            return self._responses.pop(0)
        if args[0] == "conv-status":
            return _ok(conv_found=True, in_progress=False)
        return HelperResult(ok=True, code=0, data={"ok": True, "code": 0})


def test_executor_spec_validation_for_gemini_desktop() -> None:
    spec = _desktop_spec()
    assert spec.kind == "gemini_desktop"
    ex = build_executor(spec, {})
    assert isinstance(ex, GeminiDesktopExecutor)

    with pytest.raises(ValidationError):
        _desktop_spec(capabilities=frozenset())
    with pytest.raises(ValidationError):
        _desktop_spec(profile="gemini")
    with pytest.raises(ValidationError):
        _desktop_spec(base_url="https://example.com")
    with pytest.raises(ValidationError):
        _desktop_spec(api_key_env="GEMINI_API_KEY")
    with pytest.raises(ValidationError):
        _desktop_spec(reasoning_effort="high")


def test_ipc_roundtrip_and_symlink_rejection(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    proj = mount / "sub"
    proj.mkdir(parents=True)

    ipc = gd_ipc.create_turn_ipc(mount, proj, "oc_test_1", "Hello فارسی")
    assert ipc.prompt_path.is_file()
    prompt_body = ipc.prompt_path.read_text(encoding="utf-8")
    assert "Hello فارسی" in prompt_body
    assert "Only after every file modification is saved to disk" in prompt_body
    assert "Only after all file edits are saved to disk" in gd_ipc.build_wrapper_prompt(ipc)
    assert ipc.done_marker == "DONE:oc_test_1"
    assert gd_ipc.read_completed_result(ipc) is None

    # Incomplete file without sentinel must stay pending
    ipc.result_path.write_text("partial text\n", encoding="utf-8")
    assert gd_ipc.read_completed_result(ipc) is None

    # Completed sentinel strips the final marker line cleanly
    ipc.result_path.write_text("Line 1\nLine 2\nDONE:oc_test_1\n", encoding="utf-8")
    assert gd_ipc.read_completed_result(ipc) == "Line 1\nLine 2"

    # Cleanup removes turn dir and empty root
    gd_ipc.cleanup_turn_ipc(ipc)
    assert not ipc.turn_dir.exists()
    assert not ipc.ipc_root.exists()

    # On macOS, a Finder-created .DS_Store inside .onechat-gemini-ipc does not block root cleanup,
    # while unrelated sibling entries keep .onechat-gemini-ipc intact.
    ipc_ds = gd_ipc.create_turn_ipc(mount, proj, "oc_test_ds", "ds test")
    (ipc_ds.ipc_root / ".DS_Store").write_bytes(b"finder")
    with mock.patch.object(gd_ipc.sys, "platform", "darwin"):
        gd_ipc.cleanup_turn_ipc(ipc_ds)
    assert not ipc_ds.ipc_root.exists()

    ipc_keep = gd_ipc.create_turn_ipc(mount, proj, "oc_test_keep", "keep test")
    (ipc_keep.ipc_root / ".DS_Store").write_bytes(b"finder")
    (ipc_keep.ipc_root / "other_turn").mkdir()
    with mock.patch.object(gd_ipc.sys, "platform", "darwin"):
        gd_ipc.cleanup_turn_ipc(ipc_keep)
    assert ipc_keep.ipc_root.exists()
    assert (ipc_keep.ipc_root / "other_turn").exists()
    assert (ipc_keep.ipc_root / ".DS_Store").exists()
    (ipc_keep.ipc_root / ".DS_Store").unlink()
    (ipc_keep.ipc_root / "other_turn").rmdir()
    ipc_keep.ipc_root.rmdir()

    # Symlink IPC root must be rejected
    evil_target = tmp_path / "outside"
    evil_target.mkdir()
    try:
        (mount / gd_ipc.IPC_DIR_NAME).symlink_to(evil_target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows requires Developer Mode or symlink permission")
        raise
    with pytest.raises(ValueError, match="symlink|reparse"):
        gd_ipc.create_turn_ipc(mount, proj, "oc_test_2", "blocked")


def test_ipc_rejects_workdir_outside_mount(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    outside = tmp_path / "other"
    mount.mkdir()
    outside.mkdir()
    with pytest.raises(ValueError, match="outside mount"):
        gd_ipc.create_turn_ipc(mount, outside, "oc_escape", "no")


def test_windows_compile_argv_and_reparse_point_logic(tmp_path: Path) -> None:
    fake_state = tmp_path / "state"
    fake_out = fake_state / "bin" / "onechat-gemini-uia.exe"
    with (
        mock.patch.object(gd_helper, "IS_WINDOWS", True),
        mock.patch.object(gd_helper, "IS_MACOS", False),
    ):
        argv = gd_helper._compile_argv(r"C:\Windows\...\csc.exe", fake_out, fake_state)
        assert "/target:exe" in argv
        assert f"/out:{fake_out}" in argv
        assert any(arg.endswith("Program.cs") for arg in argv)
        assert any(arg.endswith("Submission.cs") for arg in argv)
        assert len(gd_helper.CSHARP_SOURCES) == 8

    # Simulate NTFS reparse point attribute (0x0400)
    fake_stat = mock.MagicMock(st_mode=0o040755, st_file_attributes=0x0400)
    with (
        mock.patch.object(win_compat, "IS_WINDOWS", True),
        mock.patch("os.lstat", return_value=fake_stat),
    ):
        assert win_compat.is_reparse_point_path(tmp_path / "junction") is True


def test_parse_last_json_object_skips_noise() -> None:
    raw = (
        "sandbox_extension_consume failed: 22 (Invalid argument)\n"
        '{"ok":true,"code":0,"mount_dir":"/tmp/x"}\n'
    )
    assert gd_helper._parse_last_json_object(raw) == {"ok": True, "code": 0, "mount_dir": "/tmp/x"}
    assert gd_helper._parse_last_json_object("plain text only") is None


def test_hidden_subprocess_kwargs_per_os() -> None:
    with mock.patch.object(win_compat, "IS_WINDOWS", True):
        kw = win_compat.hidden_subprocess_kwargs()
        assert "creationflags" in kw
    with mock.patch.object(win_compat, "IS_WINDOWS", False):
        kw = win_compat.hidden_subprocess_kwargs()
        assert kw == {"start_new_session": True}


async def test_run_fresh_slot_and_followup_reuse(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    proj = mount / "app"
    proj.mkdir(parents=True)
    events: list[str] = []

    def write_result(args: list[str], answer: str) -> None:
        prompt_arg = args[args.index("--prompt") + 1]
        marker = prompt_arg.split("`")[-2]
        turn_id = marker.removeprefix("DONE:")
        res_file = mount / gd_ipc.IPC_DIR_NAME / turn_id / "result.md"
        res_file.write_text(f"{answer}\n{marker}\n", encoding="utf-8")

    # Turn 1: fresh slot via prepare-slot
    helper1 = FakeDesktopHelper(
        [
            HelperResult(
                ok=True,
                code=0,
                data={
                    "gemini_running": True,
                    "active_user_alias": "user2",
                    "ui_model_name": "Neon, Choose model",
                },
            ),
            HelperResult(
                ok=True,
                code=0,
                data={"mount_dir": str(mount), "active_user_alias": "user2"},
            ),
            HelperResult(ok=True, code=0, data={"conv_id": "sidebar.conversation.c_abc"}),
            HelperResult(ok=True, code=0, data={"ok": True, "code": 0}),
        ]
    )
    helper1.on_send = lambda args: write_result(args, "Turn 1 answer")

    ex1 = GeminiDesktopExecutor(
        _desktop_spec(), state_dir=tmp_path / "state", helper=helper1, poll_interval_s=0.05
    )
    res1 = await ex1.run(
        TurnRequest(prompt="hi", workdir=proj, timeout_s=30),
        on_event=lambda e: events.append(e.text),
    )
    assert res1.stop == Stop.DONE
    assert res1.text == "Turn 1 answer"
    assert res1.native_session_id == "sidebar.conversation.c_abc"
    assert res1.served_model == "Neon"
    assert res1.served_model_reason is None
    assert any(c[0] == "prepare-slot" for c in helper1.calls)
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()
    assert events

    # Turn 2: reuses existing native_session_id via conv-status (no prepare-slot)
    helper2 = FakeDesktopHelper(
        [
            HelperResult(
                ok=True,
                code=0,
                data={
                    "gemini_running": True,
                    "active_user_alias": "user2",
                    "ui_model_name": "Neon, Choose model",
                },
            ),
            HelperResult(
                ok=True,
                code=0,
                data={"mount_dir": str(mount), "active_user_alias": "user2"},
            ),
            HelperResult(ok=True, code=0, data={"conv_found": True}),
            HelperResult(ok=True, code=0, data={"ok": True, "code": 0}),
        ]
    )
    helper2.on_send = lambda args: write_result(args, "Turn 2 remembered")

    ex2 = GeminiDesktopExecutor(
        _desktop_spec(), state_dir=tmp_path / "state", helper=helper2, poll_interval_s=0.05
    )
    res2 = await ex2.run(
        TurnRequest(
            prompt="follow up",
            workdir=proj,
            native_session_id="sidebar.conversation.c_abc",
            timeout_s=30,
        )
    )
    assert res2.stop == Stop.DONE
    assert res2.text == "Turn 2 remembered"
    assert res2.native_session_id == "sidebar.conversation.c_abc"
    assert not any(c[0] == "prepare-slot" for c in helper2.calls)


async def test_run_fails_closed_when_not_running_or_missing_tcc(tmp_path: Path) -> None:
    proj = tmp_path / "app"
    proj.mkdir()

    # App not running
    h1 = FakeDesktopHelper([HelperResult(ok=True, code=0, data={"gemini_running": False})])
    ex1 = GeminiDesktopExecutor(_desktop_spec(), state_dir=tmp_path / "s1", helper=h1)
    r1 = await ex1.run(TurnRequest(prompt="hi", workdir=proj, timeout_s=10))
    assert r1.stop == Stop.ERROR
    assert r1.error_kind == "structural_local"
    assert "not running" in (r1.error or "")

    # Missing accessibility permission (exit code 10)
    h2 = FakeDesktopHelper(
        [HelperResult(ok=False, code=10, data={}, error="Accessibility permission required")]
    )
    ex2 = GeminiDesktopExecutor(_desktop_spec(), state_dir=tmp_path / "s2", helper=h2)
    r2 = await ex2.run(TurnRequest(prompt="hi", workdir=proj, timeout_s=10))
    assert r2.stop == Stop.ERROR
    assert r2.error_kind == "structural_local"
    assert r2.served_model_reason == "no_model_call"


async def test_timeout_stops_active_conversation_and_cleans_ipc(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    proj = mount / "app"
    proj.mkdir(parents=True)

    h = FakeDesktopHelper(
        [
            HelperResult(ok=True, code=0, data={"gemini_running": True, "active_user_alias": "u1"}),
            HelperResult(
                ok=True, code=0, data={"mount_dir": str(mount), "active_user_alias": "u1"}
            ),
            HelperResult(ok=True, code=0, data={"conv_found": True}),
            HelperResult(ok=True, code=0, data={"ok": True, "code": 0}),
            # conv-status polling returns working
            HelperResult(ok=True, code=0, data={"conv_found": True, "in_progress": True}),
            # best-effort stop call on timeout
            HelperResult(ok=True, code=0, data={"stopped": True}),
        ]
    )
    ex = GeminiDesktopExecutor(
        _desktop_spec(), state_dir=tmp_path / "s", helper=h, poll_interval_s=0.05
    )
    res = await ex.run(
        TurnRequest(
            prompt="slow",
            workdir=proj,
            native_session_id="sidebar.conversation.c_slow",
            timeout_s=1,
        )
    )
    assert res.stop == Stop.TIMEOUT
    assert any(c[0] == "stop" for c in h.calls)
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


async def test_cancel_calls_stop_and_cleans_ipc(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    proj = mount / "app"
    proj.mkdir(parents=True)

    h = FakeDesktopHelper(
        [
            HelperResult(ok=True, code=0, data={"gemini_running": True, "active_user_alias": "u1"}),
            HelperResult(
                ok=True, code=0, data={"mount_dir": str(mount), "active_user_alias": "u1"}
            ),
            HelperResult(ok=True, code=0, data={"conv_found": True}),
            HelperResult(ok=True, code=0, data={"ok": True, "code": 0}),
            _ok(conv_found=True, in_progress=True),
            HelperResult(ok=True, code=0, data={"stopped": True}),
        ]
    )
    ex = GeminiDesktopExecutor(
        _desktop_spec(), state_dir=tmp_path / "s", helper=h, poll_interval_s=0.5
    )
    task = asyncio.create_task(
        ex.run(
            TurnRequest(
                prompt="cancel me",
                workdir=proj,
                native_session_id="sidebar.conversation.c_cancel",
                timeout_s=30,
            )
        )
    )
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert any(c[0] == "stop" for c in h.calls)
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


async def test_needs_attention_dismisses_backup_prompt_once(tmp_path: Path, monkeypatch) -> None:
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    mount = tmp_path / "mount"
    proj = mount / "app"
    proj.mkdir(parents=True)
    events: list[str] = []
    sent_marker: list[str] = []

    class BackupPromptHelper(FakeDesktopHelper):
        async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
            self.calls.append(list(args))
            cmd = args[0]
            if cmd == "check":
                return HelperResult(
                    ok=True, code=0, data={"gemini_running": True, "active_user_alias": "u1"}
                )
            if cmd == "resolve-mount":
                return HelperResult(
                    ok=True, code=0, data={"mount_dir": str(mount), "active_user_alias": "u1"}
                )
            if cmd == "conv-status":
                if not sent_marker:
                    return _ok(conv_found=True, in_progress=False)
                if any(c[0] == "dismiss-backup-prompt" for c in self.calls):
                    marker = sent_marker[0]
                    tid = marker.removeprefix("DONE:")
                    rf = mount / gd_ipc.IPC_DIR_NAME / tid / "result.md"
                    rf.write_text(f"Recovered\n{marker}\n", encoding="utf-8")
                    return HelperResult(
                        ok=True, code=0, data={"conv_found": True, "in_progress": False}
                    )
                return HelperResult(
                    ok=True, code=0, data={"conv_found": True, "needs_attention": True}
                )
            if cmd == "send":
                prompt_arg = args[args.index("--prompt") + 1]
                sent_marker.append(prompt_arg.split("`")[-2])
                return HelperResult(ok=True, code=0, data={"ok": True, "code": 0})
            if cmd == "dismiss-backup-prompt":
                return HelperResult(ok=True, code=0, data={"ok": True, "backup_skipped": True})
            return HelperResult(ok=True, code=0, data={"ok": True})

    helper = BackupPromptHelper()
    ex = GeminiDesktopExecutor(
        _desktop_spec(), state_dir=tmp_path / "s", helper=helper, poll_interval_s=0.05
    )
    res = await ex.run(
        TurnRequest(
            prompt="test backup dismissal",
            workdir=proj,
            native_session_id="sidebar.conversation.c_bp",
            timeout_s=30,
        ),
        on_event=lambda e: events.append(e.text),
    )
    assert res.stop == Stop.DONE
    assert res.text == "Recovered"
    assert sum(1 for c in helper.calls if c[0] == "dismiss-backup-prompt") == 1
    assert any("backup-limit" in ev for ev in events)


async def test_followup_waits_for_previous_turn_to_go_idle(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    proj = mount / "app"
    proj.mkdir(parents=True)
    events: list[str] = []
    status_calls = 0

    class BusyThenIdleHelper(FakeDesktopHelper):
        async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
            nonlocal status_calls
            self.calls.append(list(args))
            cmd = args[0]
            if cmd == "check":
                return HelperResult(
                    ok=True, code=0, data={"gemini_running": True, "active_user_alias": "u1"}
                )
            if cmd == "resolve-mount":
                return HelperResult(
                    ok=True, code=0, data={"mount_dir": str(mount), "active_user_alias": "u1"}
                )
            if cmd == "conv-status":
                status_calls += 1
                if status_calls == 1:
                    return HelperResult(
                        ok=True, code=0, data={"conv_found": True, "has_stop_button": True}
                    )
                return HelperResult(
                    ok=True,
                    code=0,
                    data={"conv_found": True, "in_progress": False, "has_stop_button": False},
                )
            if cmd == "send":
                prompt_arg = args[args.index("--prompt") + 1]
                marker = prompt_arg.split("`")[-2]
                tid = marker.removeprefix("DONE:")
                rf = mount / gd_ipc.IPC_DIR_NAME / tid / "result.md"
                rf.write_text(f"After idle\n{marker}\n", encoding="utf-8")
                return HelperResult(ok=True, code=0, data={"ok": True, "code": 0})
            return HelperResult(ok=True, code=0, data={"ok": True})

    ex = GeminiDesktopExecutor(
        _desktop_spec(),
        state_dir=tmp_path / "s",
        helper=BusyThenIdleHelper(),
        poll_interval_s=0.05,
    )
    res = await ex.run(
        TurnRequest(
            prompt="follow up immediately",
            workdir=proj,
            native_session_id="sidebar.conversation.c_busy",
            timeout_s=30,
        ),
        on_event=lambda e: events.append(e.text),
    )
    assert res.stop == Stop.DONE
    assert res.text == "After idle"
    assert status_calls >= 2
    assert any("settle" in ev for ev in events)


@pytest.mark.parametrize("tid", ["../escape", "/tmp/outside", "x\\y", ".", "x:stream", "x\ny"])
def test_ipc_rejects_invalid_id(tmp_path, tid):
    if tid.startswith("/"):
        tid = str(tmp_path / "absolute")
    with pytest.raises(ValueError):
        gd_ipc.create_turn_ipc(tmp_path, tmp_path, tid, "task")


def test_ipc_exclusive_creation_and_cleanup(tmp_path):
    ipc = gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "first")
    with pytest.raises(FileExistsError):
        gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "second")
    assert "first" in ipc.prompt_path.read_text()
    other = ipc.turn_dir / "unrelated"
    other.write_text("safe")
    gd_ipc.cleanup_turn_ipc(ipc)
    assert other.read_text() == "safe"
    assert not ipc.prompt_path.exists()


def test_ipc_refuses_hard_links_and_failed_write(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.write_text("private\nDONE:test\n")
    link = tmp_path / "link"
    link.hardlink_to(outside)
    with pytest.raises(FileExistsError):
        gd_ipc._write_file_no_follow(link, "changed")
    assert outside.read_text() == "private\nDONE:test\n"
    ipc = gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "prompt")
    ipc.result_path.hardlink_to(outside)
    with pytest.raises(ValueError):
        gd_ipc.read_completed_result(ipc)
    gd_ipc.cleanup_turn_ipc(ipc)
    monkeypatch.setattr(gd_ipc, "_write_file_no_follow", mock.Mock(side_effect=OSError()))
    with pytest.raises(OSError):
        gd_ipc.create_turn_ipc(tmp_path, tmp_path, "other", "task")
    assert not (ipc.ipc_root / "other").exists()


@pytest.mark.parametrize("body", ["", "answer\nDONE:test", "a" * 65, "answer\u2028DONE:test"])
def test_ipc_rejects_blank_duplicate_and_oversized(tmp_path, body, monkeypatch):
    monkeypatch.setattr(gd_ipc, "MAX_DESKTOP_TEXT_CHARS", 64)
    ipc = gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "x")
    ipc.result_path.write_text(body + "\nDONE:test\n", encoding="utf-8")
    with pytest.raises(ValueError):
        gd_ipc.read_completed_result(ipc)


def test_ipc_directory_substitution(tmp_path):
    ipc = gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "x")
    ipc.turn_dir.rename(ipc.ipc_root / "previous")
    ipc.turn_dir.mkdir()
    ipc.result_path.write_text("fake\nDONE:test\n")
    with pytest.raises(ValueError):
        gd_ipc.read_completed_result(ipc)
    gd_ipc.cleanup_turn_ipc(ipc)
    assert ipc.result_path.exists()


def test_windows_lock_byte_and_position(tmp_path, monkeypatch):
    crt = mock.Mock()
    monkeypatch.setattr(win_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(win_compat, "msvcrt", crt, raising=False)
    with (tmp_path / "lock").open("a+") as handle:
        win_compat.acquire_file_lock(handle)
        assert (tmp_path / "lock").stat().st_size >= 1
        handle.seek(1)
        win_compat.release_file_lock(handle)
        assert handle.tell() == 1
        win_compat.acquire_file_lock(handle, non_blocking=True)
        assert handle.tell() == 1
        win_compat.release_file_lock(handle)


def test_windows_pid_types(monkeypatch):
    import ctypes

    dll = mock.Mock()
    dll.OpenProcess.return_value = 2**36
    dll.WaitForSingleObject.return_value = 258
    monkeypatch.setattr(win_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(win_compat, "ctypes", ctypes, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: dll, raising=False)
    assert win_compat.is_pid_alive(42)
    assert dll.OpenProcess.restype is ctypes.c_void_p
    assert dll.CloseHandle.argtypes[0] is ctypes.c_void_p
    dll.CloseHandle.assert_called_once_with(2**36)
    assert not win_compat.is_pid_alive(2**32 + 42)


def test_windows_compiler_charset_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(gd_helper, "IS_WINDOWS", True)
    monkeypatch.delenv("SYSTEMROOT", raising=False)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    compiler = tmp_path / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    compiler.parent.mkdir(parents=True)
    compiler.touch()
    assert gd_helper.resolve_compiler() == str(compiler)
    assert "/codepage:65001" in gd_helper._compile_argv(str(compiler), tmp_path / "a", tmp_path)
    monkeypatch.setattr(win_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(win_compat, "IS_MACOS", False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    app = tmp_path / "AppData/Local/Google/Gemini/Gemini.exe"
    app.parent.mkdir(parents=True)
    app.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert win_compat.gemini_app_installed()


def test_helper_rejects_invalid_stamp_and_missing_sources(tmp_path, monkeypatch):
    binary = gd_helper.helper_binary_path(tmp_path)
    binary.parent.mkdir()
    binary.write_bytes(b"binary")
    stamp = gd_helper._stamp_path(binary)
    stamp.write_bytes(b"\xff")
    assert not gd_helper.is_helper_ready(tmp_path)
    monkeypatch.setattr(gd_helper, "NATIVE_MAC_DIR", tmp_path)
    monkeypatch.setattr(gd_helper, "NATIVE_WIN_DIR", tmp_path)
    with pytest.raises(FileNotFoundError):
        gd_helper.compute_source_digest()


@pytest.mark.skipif(win_compat.IS_WINDOWS, reason="POSIX link and process group semantics")
async def test_helper_no_linked_state_or_orphan_on_leader_exit(tmp_path, monkeypatch):
    import os
    import signal

    parent = tmp_path / "state"
    parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        win_compat.ensure_private_dir(parent)
    kill = mock.Mock()
    monkeypatch.setattr(os, "killpg", kill)
    proc = mock.Mock(pid=123, returncode=1, wait=mock.AsyncMock())
    await gd_helper._terminate_proc_group(proc)
    assert [a.args[1] for a in kill.call_args_list if a.args[1]] == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize(
    ("out", "rc"),
    [
        (b'{"ok":"false","code":0}', 0),
        (b'{"ok":true,"code":0}', 1),
        (b'{"ok":true,"code":"invalid"}', 0),
    ],
)
async def test_helper_fail_closed_environment(tmp_path, monkeypatch, out, rc):
    helper = gd_helper.NativeHelperClient(tmp_path)
    monkeypatch.setattr(helper, "ensure_binary", lambda *_: tmp_path / "native")
    monkeypatch.setenv("GEMINI_AGENT_USER_ALIAS", "untrusted")
    monkeypatch.setenv("UNRELATED_API_KEY", "super-secret")
    proc = mock.Mock(returncode=rc, communicate=mock.AsyncMock(return_value=(out, b"")))
    spawn = mock.AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await helper.call(["check"])
    assert not result.ok
    assert (
        not {"GEMINI_AGENT_USER_ALIAS", "UNRELATED_API_KEY"} & spawn.call_args.kwargs["env"].keys()
    )


def test_build_integrity_and_windows_versioned_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(gd_helper, "IS_WINDOWS", True)
    monkeypatch.setattr(gd_helper, "IS_MACOS", False)
    monkeypatch.setattr(gd_helper, "supported_platform", lambda: True)
    monkeypatch.setattr(gd_helper, "resolve_compiler", lambda: "csc.exe")
    monkeypatch.setattr(gd_helper, "compute_source_digest", lambda: "a" * 64)

    def fake_compile(args, *_):
        Path(next(arg[5:] for arg in args if arg.startswith("/out:"))).write_bytes(b"valid")

    monkeypatch.setattr(gd_helper, "_compile", fake_compile, raising=False)
    first = gd_helper.ensure_helper_built(tmp_path)
    assert gd_helper.is_helper_ready(tmp_path)
    first.write_bytes(b"corrupt")
    assert not gd_helper.is_helper_ready(tmp_path)
    monkeypatch.setattr(gd_helper, "compute_source_digest", lambda: "b" * 64)
    assert first != gd_helper.ensure_helper_built(tmp_path)


@pytest.mark.skipif(win_compat.IS_WINDOWS, reason="POSIX compiler group")
async def test_compiler_cancelled_and_reaped(tmp_path, monkeypatch):
    import sys

    marker = tmp_path / "pid"
    monkeypatch.setattr(gd_helper, "supported_platform", lambda: True)
    monkeypatch.setattr(gd_helper, "resolve_compiler", lambda: sys.executable)
    monkeypatch.setattr(
        gd_helper,
        "_compile_argv",
        lambda *args: [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(15)",
            str(marker),
        ],
    )
    client = gd_helper.NativeHelperClient(tmp_path)
    task = asyncio.create_task(client.call(["check"]))
    try:
        async with asyncio.timeout(3):
            while not marker.exists() or not marker.read_text():
                if task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not win_compat.is_pid_alive(int(marker.read_text()))
    finally:
        if marker.exists() and win_compat.is_pid_alive(int(marker.read_text())):
            import os
            import signal

            os.kill(int(marker.read_text()), signal.SIGTERM)


def _ok(**data):
    return HelperResult(True, 0, data)


def _mount(tmp_path: Path) -> Path:
    mount = tmp_path / "mount"
    mount.mkdir(exist_ok=True)
    return mount


def _script(tmp_path, *responses, **spec):
    mount = _mount(tmp_path)
    h = FakeDesktopHelper(
        [
            _ok(gemini_running=True, active_user_alias="alias"),
            _ok(mount_dir=str(mount), active_user_alias="alias"),
            *responses,
        ]
    )
    return h, GeminiDesktopExecutor(
        _desktop_spec(**spec), helper=h, state_dir=tmp_path / "state", poll_interval_s=0.05
    )


def _request(tmp_path):
    return TurnRequest(
        prompt="hello", native_session_id="c_abc", workdir=_mount(tmp_path), timeout_s=1
    )


@pytest.mark.parametrize("field", ["api_key_env", "base_url", "profile", "desktop_state_dir"])
def test_reject_empty_options(field):
    with pytest.raises(ValidationError):
        _desktop_spec(**{field: ""})
    with pytest.raises(ValidationError):
        _desktop_spec(kind="cli", profile="gemini", desktop_state_dir="somewhere")


@pytest.mark.parametrize(
    "state",
    [
        {"conv_found": False},
        {"conv_found": True, "in_progress": True},
        {"conv_found": True, "pending_send": True},
        {"conv_found": True, "needs_attention": True},
        {"conv_found": True, "failed_badge": True},
        {"conv_found": True, "badge": "failed"},
        {"conv_found": True, "stop_button_state": "uncertain"},
        {"conv_found": True, "account_verified": False},
    ],
)
async def test_never_send_to_stale_or_busy_slot(tmp_path, monkeypatch, state):
    from onechat.executors.gemini_desktop import executor as gd
    from onechat.router_helpers import stale_session

    monkeypatch.setattr(gd, "_IDLE_BEFORE_FOLLOWUP_WAIT_S", 0.04)
    h, ex = _script(tmp_path, _ok(**state), _ok(**state))
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    expects_stale = (
        state["conv_found"] is False
        or state.get("failed_badge") is True
        or state.get("badge") == "failed"
    )
    assert stale_session(res.error) == expects_stale
    assert all(c[0] not in ("prepare-slot", "send", "stop") for c in h.calls)
    assert res.error_kind == "runner_local"


async def test_retry_transient_status_before_followup(tmp_path):
    h, ex = _script(
        tmp_path,
        _ok(conv_found=True, in_progress=True),
        HelperResult(False, 124, {}, "timeout"),
        _ok(conv_found=True, in_progress=False),
        HelperResult(False, 18, {"submission_state": "pre_send_failed"}, "busy"),
    )
    res = await ex.run(_request(tmp_path))
    assert [c[0] for c in h.calls[2:]] == ["conv-status"] * 3 + ["send"]
    assert res.error_kind == "runner_local"


@pytest.mark.parametrize(
    "status",
    [
        _ok(conv_found=False),
        _ok(conv_found=True, account_verified=False),
        HelperResult(False, 20, {}, "drift"),
        _ok(conv_found=True, failed_badge=True),
    ],
)
async def test_poll_detects_lost_conversation_or_account(tmp_path, status):
    h, ex = _script(tmp_path, _ok(conv_found=True), _ok(), status)
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert not any(c[0] == "dismiss-backup-prompt" for c in h.calls)


async def test_idle_even_without_observed_progress(tmp_path, monkeypatch):
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    monkeypatch.setattr(gd, "_IDLE_WITHOUT_RESULT_GRACE_S", 0.03)
    _, ex = _script(
        tmp_path, _ok(conv_found=True), _ok(), *[_ok(conv_found=True, in_progress=False)] * 5
    )
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR and "stopped without writing" in res.error


async def test_attention_episodes_and_manual_approval(tmp_path, monkeypatch):
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    attention = _ok(conv_found=True, needs_attention=True, has_stop_button=True)
    h, ex = _script(
        tmp_path,
        _ok(conv_found=True),
        _ok(),
        _ok(conv_found=True, needs_attention=True, waiting_tool_name="edit"),
        _ok(conv_found=True, in_progress=True),
        attention,
        _ok(),
        attention,
        _ok(conv_found=True, in_progress=False),
        attention,
        _ok(),
        _ok(conv_found=False),
    )
    await ex.run(_request(tmp_path))
    dismiss = [c for c in h.calls if c[0] == "dismiss-backup-prompt"]
    assert (
        dismiss
        == [["dismiss-backup-prompt", "--conv-id", "c_abc", "--expected-account", "alias"]] * 2
    )
    assert h.calls[5][0] == "conv-status"


async def test_account_drift_and_transient_cooldown(tmp_path):
    from onechat.quota import QuotaBook
    from onechat.store import Store

    h, ex = _script(tmp_path, _ok(conv_found=True), _ok())
    h._responses[1].data["active_user_alias"] = "other"
    res = await ex.run(_request(tmp_path))
    assert len(h.calls) == 2 and res.stop == Stop.ERROR
    store = Store(":memory:")
    book = QuotaBook(store)
    for code in (12, 13, 17, 18, 19, 20, 124):
        kind = gd_helper.classify_helper_error_kind(code, "")
        assert kind == "runner_local"
        book.record(
            ex.spec, res.model_copy(update={"error_kind": kind}), "s", None, sole_usable=True
        )
        assert store.get_cooldown(ex.spec.id) is None
    book.record(
        ex.spec,
        res.model_copy(update={"error_kind": "structural_local"}),
        "s",
        None,
        sole_usable=True,
    )
    assert store.get_cooldown(ex.spec.id) is None
    store.close()


async def test_redaction_diagnose_and_model_precedence(tmp_path):
    from onechat.executors.gemini_desktop.executor import _extract_model_name

    secret = "configured-private-value"
    h, ex = _script(
        tmp_path, _ok(conv_found=True), _ok(ui_model_name="Neon, Choose model"), env={"X": secret}
    )
    h._responses[0].data["ui_model_name"] = "Previous"

    def write(args):
        tid = args[args.index("--prompt") + 1].split("DONE:")[-1].split("`")[0]
        (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME / tid / "result.md").write_text(
            f"result {secret} token=sensitive\nDONE:{tid}\n"
        )

    h.on_send = write
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.DONE and res.served_model == "Neon"
    assert secret not in res.text and "sensitive" not in res.text
    h._responses = [
        _ok(
            connected_folders=["/Users/alice/private"],
            active_user_alias=secret,
            metadata={"other": secret},
            gemini_running=True,
        )
    ]
    status = await ex.diagnose()
    assert secret not in str(status) and "alice" not in str(status)
    assert status["gemini_running"]
    assert _extract_model_name(", Choose model") is None
    assert _extract_model_name("Open mode picker, currently Neon") == "Neon"


async def test_unknown_dispatch_stops_and_cleans(tmp_path):
    h, ex = _script(tmp_path, _ok(conv_found=True), HelperResult(False, 124, {}, "timeout"))
    res = await ex.run(_request(tmp_path))
    assert h.calls[-1][0] == "stop"
    assert res.served_model_reason == "unconfirmed"
    assert not (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME).exists()


async def test_cancellation_during_ipc_creation(tmp_path, monkeypatch):
    import time

    from onechat.executors.gemini_desktop import executor as gd

    h, ex = _script(tmp_path, _ok(conv_found=True), _ok())
    creating = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow(*args):
        loop.call_soon_threadsafe(creating.set)
        time.sleep(0.12)
        return gd_ipc.create_turn_ipc(*args)

    monkeypatch.setattr(gd, "create_turn_ipc", slow)
    task = asyncio.create_task(ex.run(_request(tmp_path)))
    await asyncio.wait_for(creating.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.15)
    assert not (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME).exists()
    assert not any(c[0] == "stop" for c in h.calls)


async def test_serialize_desktop_even_across_sessions(tmp_path):
    h1, ex1 = _script(tmp_path, _ok(conv_found=True), _ok(), _ok(conv_found=True, in_progress=True))
    h2, ex2 = _script(tmp_path, HelperResult(False, 18, {}, "busy"))
    task = asyncio.create_task(ex1.run(_request(tmp_path)))
    try:
        async with asyncio.timeout(1):
            while len(h1.calls) < 4:
                await asyncio.sleep(0.01)
        res = await ex2.run(_request(tmp_path))
        assert res.error_kind == "runner_local" and h2.calls == []
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("windows", [False, True])
def test_native_command_boundaries(windows):
    """Both shipped sources must enforce the same UI boundaries, even on Linux CI."""
    import re

    directory = gd_helper.NATIVE_WIN_DIR if windows else gd_helper.NATIVE_MAC_DIR
    main = (directory / ("Program.cs" if windows else "Main.swift")).read_text(encoding="utf-8")
    init = next(line for line in main.splitlines() if "initPrompt =" in line)
    assert "projCanonical" not in init and "targetSlotName" not in init
    backup = main.split(
        'if (cmd == "dismiss-backup-prompt")' if windows else 'if cmd == "dismiss-backup-prompt"'
    )[1].split("conv-status")[0]
    assert "--expected-account" in backup and "--conv-id" in backup
    assert "waiting_tool_name" in main
    for path in directory.glob("*.cs" if windows else "*.swift"):
        code = path.read_text(encoding="utf-8")
        assert not re.search(
            r'(?m)^\s*(?:[?.:]\s*|(?:.*\.)?(?:error|message)\s*[:=]\s*)".*[\u4e00-\u9fff]', code
        )
        assert not re.search(r"\b(?:SendInput|SetClipboardData|NSPasteboard|dlopen)\s*\(", code)
    if windows:
        sub_cs = (directory / "Submission.cs").read_text(encoding="utf-8")
        win_cs = (directory / "WindowAndSidebar.cs").read_text(encoding="utf-8")
        uia_cs = (directory / "UiaCore.cs").read_text(encoding="utf-8")
        acct_cs = (directory / "AccountAndFolders.cs").read_text(encoding="utf-8")
        assert "badge == BadgeNames.NeedsAttention" in main
        assert "if (!idleReady)" in main and "if (!foundNewSlot)" in main
        assert "AccountAndFolders.IsPathUnder(projCanonical, mountCanonical)" in main
        assert "InvokeOnce(sendBtn)" in sub_cs
        assert "vp.CurrentValue.Trim" not in sub_cs
        assert "CultureInfo.InvariantCulture" in main
        assert "wlr.uipiDenied" in main
        assert "IsStableStoppedBadge" in main.split('if (cmd == "stop")')[1].split("if (cmd ==")[0]
        assert "uipiDenied = true" in win_cs
        assert (
            "FindSidebarConversationById(walker, mainDoc, convId) ?? item"
            not in main.split('if (cmd == "conv-status")')[1].split('if (cmd == "send")')[0]
        )
        # P1-01/02/03/06 and P2-01/02/03/04/06/10 and P3-12/14 boundaries
        assert (
            "SpecialFolder.UserProfile"
            in acct_cs.split("IsAllowedMountRoot")[1].split("public static")[0]
        )
        assert "FindUniqueFolderOptionInOverlay" in win_cs
        assert (
            "SameElement(uia,"
            in win_cs.split("FindUniqueFolderOptionInOverlay")[1].split("FolderLabelMatches")[0]
        )
        assert (
            "preOverlays"
            in win_cs.split("FindUniqueFolderOptionInOverlay")[1].split("FolderLabelMatches")[0]
        )
        assert "parent ?? mainDoc" not in win_cs
        assert "IsRenameDialog" in win_cs
        assert "StrictSearchOutcome" in uia_cs and "FindFirstStrict" in uia_cs
        assert "if (depth >= maxDepth) return StrictSearchResult.NotFound();" not in uia_cs
        assert "FindStopButtonStrict" in win_cs
        assert (
            "BadgeNames.Failed"
            in main.split('if (cmd == "send")')[1].split('if (cmd == "stop")')[0]
        )
        assert "curItem.badge == BadgeNames.Failed" in main.split('if (cmd == "prepare-slot")')[1]
        assert "SameElement(uia, editor, edNow)" in sub_cs
        assert "br.ok = cleared" in backup or "ok = cleared" in backup
        assert (
            '_args[0] == "prepare-slot"'
            in main.split("Dispatch();")[1].split("Console.WriteLine")[0]
        )
        backup_helper = main.split("FindVerifiedBackupContinueButton")[1].split("Dispatch()")[0]
        assert "if (!isDialog && !hasSettingsLink)" not in backup_helper
        assert "hasSettingsLink" in backup_helper
        non_comment_win = "\n".join(
            line for line in win_cs.splitlines() if not line.lstrip().startswith("//")
        )
        assert not re.search(r"[\u4e00-\u9fff]", non_comment_win)
    else:
        acct_sw = (directory / "AccountAndFolders.swift").read_text(encoding="utf-8")
        sub_sw = (directory / "Submission.swift").read_text(encoding="utf-8")
        win_sw = (directory / "WindowAndSidebar.swift").read_text(encoding="utf-8")
        assert "NSHomeDirectory()" in acct_sw.split("isAllowedMountRoot")[1].split("func ")[0]
        assert "if hasSettingsLink { return true }" not in backup
        assert "findSidebarConversationWithScroll" in backup
        assert "CFEqual(liveBtn, btn)" in backup
        assert (
            "item.badge == .unknown"
            in main.split('if cmd == "send"')[1].split('if cmd == "stop"')[0]
        )
        assert "hasSelectedSidebarConversation" in sub_sw
        assert (
            "expectedAccount: expectedAccount"
            in main.split("let initPrompt =")[1].split("guard sub")[0]
        )
        non_comment_sw = "\n".join(
            line for line in win_sw.splitlines() if not line.lstrip().startswith("//")
        )
        assert not re.search(r"[\u4e00-\u9fff]", non_comment_sw)


def test_windows_guide_preserves_other_turns():
    guide = (Path(__file__).parents[1] / "docs/gemini-desktop-windows-handoff.md").read_text()
    assert "rmtree(parent" not in guide
    assert 'wd = parent / "_onechat_gd_live"' not in guide
    assert "r1.native_session_id and" in guide
    assert "against .NET Framework 4.8 reference assemblies on macOS" not in guide


@pytest.mark.live
@pytest.mark.skipif(not win_compat.supported_platform(), reason="native compiler required")
def test_native_helper_selftest(tmp_path):
    import json
    import subprocess

    binary = gd_helper.ensure_helper_built(tmp_path)
    result = subprocess.run([str(binary), "self-test"], capture_output=True, timeout=30, check=True)
    assert json.loads(result.stdout)["ok"] is True


def test_no_cleanup_of_foreign_prompt_on_failed_exclusive_create(tmp_path, monkeypatch):
    original = gd_ipc._write_file_no_follow

    def collision(path, text, **kwargs):
        path.write_text("another writer")
        original(path, text, **kwargs)

    monkeypatch.setattr(gd_ipc, "_write_file_no_follow", collision)
    with pytest.raises(FileExistsError):
        gd_ipc.create_turn_ipc(tmp_path, tmp_path, "test", "prompt")
    assert (tmp_path / gd_ipc.IPC_DIR_NAME / "test/prompt.md").read_text() == "another writer"


def test_reject_relative_state_override(monkeypatch):
    monkeypatch.setenv("ONECHAT_GEMINI_DESKTOP_STATE", "relative")
    with pytest.raises(ValueError):
        win_compat.default_state_dir()


def test_windows_job_wrapper_preserves_pipe_handles(monkeypatch):
    import ctypes
    import subprocess
    import sys

    kernel = mock.Mock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    run = mock.Mock(return_value=mock.Mock(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    assert win_compat._run_in_job() == 0
    assert run.call_args.kwargs.get("stdout") is sys.stdout
    assert run.call_args.kwargs.get("stderr") is sys.stderr
    kernel.AssignProcessToJobObject.assert_called_once()


async def test_diagnostic_paths_and_false_stale_retry(tmp_path):
    from onechat.router_helpers import stale_session

    error = "session missing in /Volumes/PrivateTeam/Plan and C:\\Work\\Internal"
    h, ex = _script(tmp_path, HelperResult(False, 18, {}, error))
    res = await ex.run(_request(tmp_path))
    assert not stale_session(res.error) and "PrivateTeam" not in res.error
    h._responses = [HelperResult(False, 11, {}, error)]
    status = await ex.diagnose()
    assert "PrivateTeam" not in str(status) and "Internal" not in str(status)


async def test_untrusted_send_reply_and_account_drift_before_accepting_file(tmp_path):
    h, ex = _script(tmp_path, _ok(conv_found=True), _ok(conv_id="c_other"))
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR and len(h.calls) == 4
    h, ex = _script(
        tmp_path, _ok(conv_found=True), _ok(), _ok(conv_found=True, active_user_alias="other")
    )

    def write(args):
        tid = args[args.index("--prompt") + 1].split("DONE:")[-1].split("`")[0]
        (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME / tid / "result.md").write_text(
            f"answer\nDONE:{tid}\n"
        )

    h.on_send = write
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR and not res.text


async def test_windows_job_supervisor_kills_tree(tmp_path):
    if not win_compat.IS_WINDOWS:
        pytest.skip("requires Windows Job Objects")
    import sys

    marker = tmp_path / "child"
    command = win_compat.isolated_command(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time, pathlib; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(20)",
            str(marker),
        ]
    )
    proc = await asyncio.create_subprocess_exec(*command, **win_compat.hidden_subprocess_kwargs())
    try:
        async with asyncio.timeout(5):
            while not marker.exists() or not marker.read_text():
                await asyncio.sleep(0.05)
            pid = int(marker.read_text())
            assert win_compat.is_pid_alive(pid)
    finally:
        await gd_helper._terminate_proc_group(proc)
    async with asyncio.timeout(3):
        while win_compat.is_pid_alive(pid):
            await asyncio.sleep(0.05)


async def test_sdk_stale_desktop_rebuilds_bounded_handoff(tmp_path, monkeypatch):
    import yaml

    from onechat.sdk import OneChatClient

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "db_path": str(tmp_path / "test.db"),
                "executors": [
                    _desktop_spec(desktop_state_dir=str(tmp_path / "state")).model_dump(mode="json")
                ],
            }
        )
    )
    mount = _mount(tmp_path)
    client = OneChatClient(config_path=cfg, home=tmp_path)
    try:
        ex = client.executors["gemini-desktop"]
        header = [_ok(gemini_running=True, active_user_alias="user"), _ok(mount_dir=str(mount))]
        h = FakeDesktopHelper(
            [
                *header,
                _ok(conv_id="c_1"),
                _ok(),
                _ok(conv_found=True),
                *header,
                _ok(conv_found=False),
                *header,
                _ok(conv_id="c_2"),
                _ok(),
                _ok(conv_found=True),
            ]
        )
        prompts = []

        def write(args):
            tid = args[args.index("--prompt") + 1].split("DONE:")[-1].split("`")[0]
            turn = mount / gd_ipc.IPC_DIR_NAME / tid
            prompts.append((turn / "prompt.md").read_text())
            (turn / "result.md").write_text(f"saved context\nDONE:{tid}\n")

        h.on_send = write
        monkeypatch.setattr(ex, "_helper", h)
        session = client.session(workdir=mount)
        first = await session.ask("remember this", executor=ex.spec.id, allow_fallback=False)
        second = await session.ask("continue", executor=ex.spec.id, allow_fallback=False)
        assert first.native_session_id == "c_1" and second.native_session_id == "c_2"
        assert second.continuity_mode != "native_resume"
        assert len(prompts) == 2 and "saved context" in prompts[-1] and "continue" in prompts[-1]
    finally:
        await client.aclose()


async def test_status_loss_after_send_stops_owned_turn(tmp_path):
    h, ex = _script(
        tmp_path, _ok(conv_found=True), _ok(), *[HelperResult(False, 124, {}, "probe timeout")] * 3
    )
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert h.calls[-1][0] == "stop"
    assert not (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME).exists()


def test_ipc_result_replacement_between_stat_and_open(tmp_path, monkeypatch):
    if win_compat.IS_WINDOWS:
        pytest.skip("Windows opens reparse points directly")
    import os

    ipc = gd_ipc.create_turn_ipc(tmp_path, tmp_path, "id", "prompt")
    ipc.result_path.write_text("one\nDONE:id")
    replacement = tmp_path / "other"
    replacement.write_text("two\nDONE:id")
    original = os.open

    def swap(path, *args, **kwargs):
        if path == "result.md":
            replacement.replace(ipc.result_path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(ValueError, match="changed"):
        gd_ipc.read_completed_result(ipc)


@pytest.mark.parametrize(
    "overlap", ["state_inside_mount", "mount_inside_state", "state_equals_workdir"]
)
async def test_rejects_overlapping_state_dir_and_mount_dir(tmp_path: Path, overlap: str) -> None:
    import stat as stat_mod

    if overlap == "state_inside_mount":
        mount = tmp_path / "mount"
        state = mount / ".state"
    elif overlap == "mount_inside_state":
        state = tmp_path / "state"
        mount = state / "mount"
    else:
        mount = tmp_path / "mount"
        state = mount
    mount.mkdir(parents=True)
    if not win_compat.IS_WINDOWS:
        mount.chmod(0o755)
    orig_mode = stat_mod.S_IMODE(mount.stat().st_mode)
    existed_before = state.exists()
    h = FakeDesktopHelper(
        [
            _ok(gemini_running=True, active_user_alias="alias"),
            _ok(mount_dir=str(mount), active_user_alias="alias"),
        ]
    )
    ex = GeminiDesktopExecutor(_desktop_spec(), helper=h, state_dir=state, poll_interval_s=0.05)
    res = await ex.run(TurnRequest(prompt="hi", workdir=mount, timeout_s=5))
    assert res.stop == Stop.ERROR
    assert res.error_kind == "runner_local"
    assert "outside" in (res.error or "").lower()
    # Must fail BEFORE creating/chmodding state_dir, writing .desktop.lock, or calling helper.
    assert h.calls == []
    assert not (state / ".desktop.lock").exists()
    assert state.exists() == existed_before
    if not win_compat.IS_WINDOWS:
        assert stat_mod.S_IMODE(mount.stat().st_mode) == orig_mode
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


async def test_rejects_state_dir_inside_parent_mount_before_slot_or_ipc(tmp_path: Path) -> None:
    mount = tmp_path / "projects"
    proj = mount / "app"
    state = mount / ".state"
    proj.mkdir(parents=True)
    h = FakeDesktopHelper(
        [
            _ok(gemini_running=True, active_user_alias="alias"),
            _ok(mount_dir=str(mount), active_user_alias="alias"),
        ]
    )
    ex = GeminiDesktopExecutor(_desktop_spec(), helper=h, state_dir=state, poll_interval_s=0.05)
    res = await ex.run(TurnRequest(prompt="hi", workdir=proj, timeout_s=5))
    assert res.stop == Stop.ERROR
    assert "outside" in (res.error or "").lower()
    assert [c[0] for c in h.calls] == ["check", "resolve-mount"]
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


async def test_desktop_lock_permissions_and_explicit_release(tmp_path: Path, monkeypatch) -> None:
    import stat as stat_mod

    from onechat.executors.gemini_desktop import executor as gd

    released: list[bool] = []
    orig_release = win_compat.release_file_lock

    def track_release(fh: Any) -> None:
        released.append(True)
        orig_release(fh)

    monkeypatch.setattr(gd, "release_file_lock", track_release, raising=False)
    h, ex = _script(tmp_path, _ok(conv_found=False))
    await ex.run(_request(tmp_path))
    assert released == [True]
    if not win_compat.IS_WINDOWS:
        assert stat_mod.S_IMODE((tmp_path / "state").stat().st_mode) == 0o700
        assert stat_mod.S_IMODE((tmp_path / "state" / ".desktop.lock").stat().st_mode) == 0o600


async def test_send_pre_send_conversation_lost_triggers_stale_session(tmp_path: Path) -> None:
    from onechat.router_helpers import stale_session

    h, ex = _script(
        tmp_path,
        _ok(conv_found=True),
        HelperResult(
            ok=False,
            code=19,
            data={"submission_state": "pre_send_failed", "conv_id": "c_abc"},
            error="Conversation not found in sidebar",
        ),
    )
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert res.served_model_reason == "no_model_call"
    assert stale_session(res.error)
    assert not any(c[0] == "stop" for c in h.calls)
    assert not (_mount(tmp_path) / gd_ipc.IPC_DIR_NAME).exists()


async def test_ipc_cleanup_survives_double_cancellation_in_stop(tmp_path: Path) -> None:
    mount = _mount(tmp_path)
    stop_started = asyncio.Event()

    class HangingStopHelper(FakeDesktopHelper):
        async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
            self.calls.append(list(args))
            cmd = args[0]
            if cmd == "check":
                return _ok(gemini_running=True, active_user_alias="alias")
            if cmd == "resolve-mount":
                return _ok(mount_dir=str(mount), active_user_alias="alias")
            if cmd == "conv-status":
                if any(c[0] == "send" for c in self.calls):
                    await asyncio.sleep(5)
                return _ok(conv_found=True, in_progress=False)
            if cmd == "send":
                return _ok()
            if cmd == "stop":
                stop_started.set()
                await asyncio.sleep(5)
            return _ok()

    ex = GeminiDesktopExecutor(
        _desktop_spec(), helper=HangingStopHelper(), state_dir=tmp_path / "state"
    )
    task = asyncio.create_task(ex.run(_request(tmp_path)))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.wait_for(stop_started.wait(), 1.0)
    # Second cancellation interrupts _best_effort_stop before finally runs.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


async def test_windows_terminate_suppresses_permission_error(monkeypatch) -> None:
    monkeypatch.setattr(gd_helper, "IS_WINDOWS", True)
    proc = mock.Mock(
        pid=123,
        kill=mock.Mock(side_effect=PermissionError("already exiting")),
        wait=mock.AsyncMock(),
    )
    await gd_helper._terminate_proc_group(proc)
    proc.kill.assert_called_once()


def test_extract_model_name_handles_fullwidth_comma() -> None:
    from onechat.executors.gemini_desktop.executor import _extract_model_name

    assert _extract_model_name("Neon，选择模型") == "Neon"
    assert _extract_model_name("Neon, Choose model") == "Neon"


async def test_double_cancellation_during_ipc_creation_cleans_prompt(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    from onechat.executors.gemini_desktop import executor as gd

    mount = _mount(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_create(*args):
        started.set()
        release.wait(timeout=2.0)
        try:
            return gd_ipc.create_turn_ipc(*args)
        finally:
            finished.set()

    monkeypatch.setattr(gd, "create_turn_ipc", blocked_create)
    h, ex = _script(tmp_path, _ok(conv_found=True), _ok())
    task = asyncio.create_task(ex.run(_request(tmp_path)))
    await asyncio.to_thread(started.wait, 1.0)
    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.to_thread(finished.wait, 2.0)
    await asyncio.sleep(0.05)
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


@pytest.mark.skipif(win_compat.IS_WINDOWS, reason="POSIX process-group signals")
async def test_repeated_cancellation_still_sends_sigkill(monkeypatch) -> None:
    import os
    import signal

    kills: list[int] = []
    monkeypatch.setattr(os, "killpg", lambda _pid, sig: kills.append(sig))
    orig_sleep = asyncio.sleep
    sleeping = asyncio.Event()

    async def slow_sleep(_sec: float) -> None:
        sleeping.set()
        await orig_sleep(5)

    monkeypatch.setattr(gd_helper.asyncio, "sleep", slow_sleep)
    proc = mock.Mock(pid=321, returncode=None, wait=mock.AsyncMock(return_value=0))
    task = asyncio.create_task(gd_helper._terminate_proc_group(proc))
    await asyncio.wait_for(sleeping.wait(), 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kills == [signal.SIGTERM, signal.SIGKILL]


async def test_send_non_json_crash_treated_as_unknown_and_stops(tmp_path: Path) -> None:
    h, ex = _script(
        tmp_path,
        _ok(conv_found=True),
        HelperResult(ok=False, code=1, data={}, error="non-JSON output"),
        HelperResult(ok=False, code=16, data={"stopped": False}, error="stop_timeout"),
    )
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert res.served_model_reason == "unconfirmed"
    assert res.transport_hint == "unconfirmed_stop"
    assert h.calls[-1][0] == "stop"


async def test_router_blocks_code_fallback_after_unconfirmed_desktop_stop(tmp_path: Path) -> None:
    from onechat.config import CliProfile, RouterConfig
    from onechat.contracts import TurnResult
    from onechat.quota import QuotaBook
    from onechat.router import NoExecutorAvailable, Router
    from onechat.selector import Need
    from onechat.store import Store

    desktop_spec = _desktop_spec(id="gd-1", priority=1)
    fallback_spec = ExecutorSpec(
        id="cli-2",
        kind="cli",
        profile="codex",
        model="gpt-5-codex",
        tier=Tier.HIGH,
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        cost=CostClass.SUBSCRIPTION,
        family="openai",
        priority=2,
    )
    fallback_called = False

    class FakeUnstoppedDesktop:
        spec = desktop_spec

        def available(self) -> bool:
            return True

        async def run(self, req: TurnRequest, on_event: Any = None) -> TurnResult:
            return TurnResult(
                stop=Stop.ERROR,
                error="Submission could not be confirmed",
                error_kind="runner_local",
                transport_hint="unconfirmed_stop",
                served_model_reason="unconfirmed",
            )

    class FakeFallback:
        spec = fallback_spec

        def available(self) -> bool:
            return True

        async def run(self, req: TurnRequest, on_event: Any = None) -> TurnResult:
            nonlocal fallback_called
            fallback_called = True
            return TurnResult(stop=Stop.DONE, text="fallback ran")

    store = Store(":memory:")
    try:
        store.create_session("s1", title="s1", workdir=str(tmp_path))
        cfg = RouterConfig(
            db_path=tmp_path / "db.sqlite",
            profiles={
                "codex": CliProfile(
                    name="codex", binary="codex", new=[], resume=[], parser="codex_jsonl"
                )
            },
            executors=[desktop_spec, fallback_spec],
        )
        router = Router(
            config=cfg,
            store=store,
            executors={"gd-1": FakeUnstoppedDesktop(), "cli-2": FakeFallback()},
            quota=QuotaBook(store),
        )
        with pytest.raises(NoExecutorAvailable):
            await router.turn("s1", "edit files", Need(capability=Capability.CODE))
        assert not fallback_called
    finally:
        store.close()


def test_strict_model_pin_excludes_gemini_desktop() -> None:
    from onechat.config import TierPolicy
    from onechat.selector import Need, order_candidates

    spec = _desktop_spec(id="gd-neon", model="neon")
    strict_model = order_candidates(
        Need(model="neon", allow_fallback=False),
        Tier.HIGH,
        [spec],
        lambda _s: True,
        TierPolicy(),
    )
    assert strict_model == []
    strict_exec = order_candidates(
        Need(executor_id="gd-neon", allow_fallback=False),
        Tier.HIGH,
        [spec],
        lambda _s: True,
        TierPolicy(),
    )
    assert [s.id for s in strict_exec] == ["gd-neon"]
    strict_exec_and_model = order_candidates(
        Need(executor_id="gd-neon", model="neon", allow_fallback=False),
        Tier.HIGH,
        [spec],
        lambda _s: True,
        TierPolicy(),
    )
    assert strict_exec_and_model == []


async def test_prepare_slot_submission_unknown_marks_unconfirmed_and_stops(tmp_path: Path) -> None:
    mount = _mount(tmp_path)
    h = FakeDesktopHelper(
        [
            _ok(gemini_running=True, active_user_alias="alias"),
            _ok(mount_dir=str(mount), active_user_alias="alias"),
            HelperResult(
                ok=False,
                code=18,
                data={"submission_state": "submission_unknown", "conv_id": "c_init"},
                error="init did not settle",
            ),
            _ok(stopped=True),
        ]
    )
    ex = GeminiDesktopExecutor(
        _desktop_spec(), helper=h, state_dir=tmp_path / "state", poll_interval_s=0.05
    )
    res = await ex.run(TurnRequest(prompt="fresh task", workdir=mount, timeout_s=5))
    assert res.stop == Stop.ERROR
    assert res.served_model_reason == "unconfirmed"
    assert h.calls[-1][0] == "stop" and "c_init" in h.calls[-1]


@pytest.mark.parametrize("stage", ["send", "poll_status", "dismiss_backup"])
async def test_post_send_account_drift_sets_unconfirmed_stop(
    tmp_path: Path, monkeypatch, stage: str
) -> None:
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    if stage == "send":
        responses = [_ok(conv_found=True), HelperResult(False, 20, {}, "account drift")]
    elif stage == "poll_status":
        responses = [_ok(conv_found=True), _ok(), HelperResult(False, 20, {}, "account drift")]
    else:
        responses = [
            _ok(conv_found=True),
            _ok(),
            _ok(conv_found=True, needs_attention=True),
            HelperResult(False, 20, {}, "account drift"),
        ]
    _, ex = _script(tmp_path, *responses)
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert res.transport_hint == "unconfirmed_stop"


async def test_prepare_slot_crash_non_json_marks_unconfirmed_stop(tmp_path: Path) -> None:
    mount = _mount(tmp_path)
    h = FakeDesktopHelper(
        [
            _ok(gemini_running=True, active_user_alias="alias"),
            _ok(mount_dir=str(mount), active_user_alias="alias"),
            HelperResult(ok=False, code=1, data={}, error="non-JSON crash"),
        ]
    )
    ex = GeminiDesktopExecutor(
        _desktop_spec(), helper=h, state_dir=tmp_path / "state", poll_interval_s=0.05
    )
    res = await ex.run(TurnRequest(prompt="fresh", workdir=mount, timeout_s=5))
    assert res.stop == Stop.ERROR
    assert res.served_model_reason == "unconfirmed"
    assert res.transport_hint == "unconfirmed_stop"


async def test_poll_unselected_is_not_idle_and_idle_timeout_stops(
    tmp_path: Path, monkeypatch
) -> None:
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    monkeypatch.setattr(gd, "_IDLE_WITHOUT_RESULT_GRACE_S", 0.03)
    mount = _mount(tmp_path)
    polls = 0

    class DeselectedThenDoneHelper(FakeDesktopHelper):
        async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
            nonlocal polls
            self.calls.append(list(args))
            cmd = args[0]
            if cmd == "check":
                return _ok(gemini_running=True, active_user_alias="alias")
            if cmd == "resolve-mount":
                return _ok(mount_dir=str(mount), active_user_alias="alias")
            if cmd == "send":
                return _ok()
            if cmd == "conv-status":
                if not any(c[0] == "send" for c in self.calls):
                    return _ok(conv_found=True, in_progress=False)
                polls += 1
                if polls < 3:
                    return _ok(
                        conv_found=True,
                        conv_selected=False,
                        in_progress=False,
                        stop_button_state="unprobed",
                    )
                send_call = next(c for c in self.calls if c[0] == "send")
                tid = send_call[send_call.index("--prompt") + 1].split("DONE:")[-1].split("`")[0]
                (mount / gd_ipc.IPC_DIR_NAME / tid / "result.md").write_text(
                    f"done after deselect\nDONE:{tid}\n"
                )
                return _ok(conv_found=True, conv_selected=True, in_progress=False)
            return _ok()

    ex1 = GeminiDesktopExecutor(
        _desktop_spec(),
        helper=DeselectedThenDoneHelper(),
        state_dir=tmp_path / "s1",
        poll_interval_s=0.05,
    )
    r1 = await ex1.run(_request(tmp_path))
    assert r1.stop == Stop.DONE and r1.text == "done after deselect"

    h2, ex2 = _script(
        tmp_path,
        _ok(conv_found=True),
        _ok(),
        _ok(conv_found=True, conv_selected=True, in_progress=False, stop_button_state="absent"),
        _ok(conv_found=True, conv_selected=True, in_progress=False, stop_button_state="absent"),
        HelperResult(False, 16, {"stopped": False}, "stop_timeout"),
    )
    r2 = await ex2.run(_request(tmp_path))
    assert r2.stop == Stop.ERROR
    assert h2.calls[-1][0] == "stop"
    assert r2.transport_hint == "unconfirmed_stop"


async def test_cancellation_during_blocked_result_read_joins_before_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    from onechat.executors.gemini_desktop import executor as gd

    mount = _mount(tmp_path)
    read_entered = threading.Event()
    release_read = threading.Event()
    events_order: list[str] = []

    def slow_read(ipc):
        read_entered.set()
        release_read.wait(timeout=2.0)
        events_order.append("read_exit")
        return gd_ipc.read_completed_result(ipc)

    orig_cleanup = gd.cleanup_turn_ipc

    def tracked_cleanup(ipc):
        events_order.append("cleanup")
        orig_cleanup(ipc)

    monkeypatch.setattr(gd, "read_completed_result", slow_read)
    monkeypatch.setattr(gd, "cleanup_turn_ipc", tracked_cleanup)

    _, ex = _script(tmp_path, _ok(conv_found=True), _ok(), _ok(stopped=True))
    task = asyncio.create_task(ex.run(_request(tmp_path)))
    await asyncio.to_thread(read_entered.wait, 1.0)
    task.cancel()
    await asyncio.sleep(0.05)
    release_read.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events_order == ["read_exit", "cleanup"]
    assert not (mount / gd_ipc.IPC_DIR_NAME).exists()


def test_config_expands_desktop_state_dir_tilde_against_custom_home(tmp_path: Path) -> None:
    import yaml

    from onechat.config import load_config

    custom_home = tmp_path / "tenant-home"
    custom_home.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "db_path": str(tmp_path / "db.sqlite"),
                "executors": [
                    {
                        "id": "gd",
                        "kind": "gemini_desktop",
                        "model": "neon",
                        "tier": 3,
                        "capabilities": ["chat"],
                        "cost": "subscription",
                        "family": "google",
                        "desktop_state_dir": "~/.onechat/custom-gd",
                    }
                ],
            }
        )
    )
    cfg = load_config(cfg_path, home=custom_home)
    assert cfg.executors[0].desktop_state_dir == str(custom_home / ".onechat/custom-gd")


def test_windows_file_handle_share_modes(tmp_path: Path, monkeypatch) -> None:
    import ctypes
    from ctypes import wintypes

    created_calls: list[tuple[Any, ...]] = []

    class FakeKernel32:
        class _Fn:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._fn(*args)

        def __init__(self):
            self.CreateFileW = self._Fn(self._create)
            self.GetFileInformationByHandleEx = self._Fn(self._info_ex)
            self.GetFileInformationByHandle = self._Fn(self._info)
            self.CloseHandle = self._Fn(lambda _h: 1)

        def _create(self, *args):
            created_calls.append(args)
            return 42

        def _info_ex(self, _h, _cls, buf, _sz):
            is_dir = created_calls[-1][1] == 0x80
            buf[0] = 0x10 if is_dir else 0x80
            return 1

        def _info(self, _h, ptr):
            obj = ptr._obj
            obj.dwVolumeSerialNumber = 7
            obj.nNumberOfLinks = 1
            obj.nFileIndexHigh = 0
            obj.nFileIndexLow = 99
            return 1

    fake_msvcrt = mock.Mock(open_osfhandle=mock.Mock(return_value=11))
    monkeypatch.setattr(win_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(win_compat, "msvcrt", fake_msvcrt, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: FakeKernel32(), raising=False)
    monkeypatch.setattr(wintypes, "FILETIME", ctypes.c_uint64, raising=False)
    monkeypatch.setattr("os.close", lambda _fd: None)

    with win_compat.windows_file_handle(tmp_path / "dir", directory=True) as (fd, ident):
        assert fd is None and ident == (7, 99)
    with win_compat.windows_file_handle(tmp_path / "result.md", directory=False) as (fd, ident):
        assert fd == 11 and ident == (7, 99)
    assert created_calls[0][2] == 3
    assert created_calls[1][2] == 7


def test_desktop_state_dir_separates_helper_binary_cache(tmp_path: Path, monkeypatch) -> None:
    """OC-01: configurable desktop_state_dir must not become the native executable cache."""
    isolated_cache = tmp_path / "os-private-cache"
    monkeypatch.setattr(win_compat, "default_helper_cache_dir", lambda home=None: isolated_cache)
    state_in_projects = tmp_path / "projects" / ".state"
    ex = GeminiDesktopExecutor(_desktop_spec(desktop_state_dir=str(state_in_projects)))
    assert ex._state_dir == state_in_projects
    assert ex._helper.state_dir == isolated_cache
    assert not ex._helper.state_dir.is_relative_to(tmp_path / "projects")


@pytest.mark.parametrize("case", ["conv_disappeared", "conv_id_mismatch"])
async def test_post_send_status_anomalies_set_unconfirmed_stop(
    tmp_path: Path, monkeypatch, case: str
) -> None:
    """OC-02: post-dispatch status anomalies must block concurrent code fallback."""
    from onechat.executors.gemini_desktop import executor as gd

    monkeypatch.setattr(gd, "_STATUS_CHECK_EVERY_S", 0)
    if case == "conv_disappeared":
        bad_status = _ok(conv_found=False)
    else:
        bad_status = _ok(conv_found=True, conv_id="c_other")
    _, ex = _script(tmp_path, _ok(conv_found=True), _ok(), bad_status)
    res = await ex.run(_request(tmp_path))
    assert res.stop == Stop.ERROR
    assert res.transport_hint == "unconfirmed_stop"


async def test_abandoned_ipc_creation_leaves_no_unretrieved_task_exception(
    tmp_path: Path, monkeypatch
) -> None:
    """OC-05: double-cancelling IPC creation must not emit 'Task exception was never retrieved'."""
    import gc
    import threading

    from onechat.executors.gemini_desktop import executor as gd

    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
    started = threading.Event()
    release = threading.Event()

    def slow_create(*args):
        started.set()
        release.wait(timeout=2.0)
        return gd_ipc.create_turn_ipc(*args)

    monkeypatch.setattr(gd, "create_turn_ipc", slow_create)
    try:
        _, ex = _script(tmp_path, _ok(conv_found=True), _ok())
        task = asyncio.create_task(ex.run(_request(tmp_path)))
        await asyncio.to_thread(started.wait, 1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0.1)
        gc.collect()
        await asyncio.sleep(0.05)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)

"""Cross-platform OS primitives for the Gemini Desktop executor (macOS & Windows)."""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

if IS_WINDOWS:
    import msvcrt


def default_state_dir(home: Path | None = None) -> Path:
    """Return the platform-appropriate private state directory for Gemini Desktop."""
    override = os.environ.get("ONECHAT_GEMINI_DESKTOP_STATE", "").strip()
    if override:
        state = Path(override).expanduser()
        if not state.is_absolute():
            raise ValueError("ONECHAT_GEMINI_DESKTOP_STATE must be an absolute path")
        return state
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else (home or Path.home()) / "AppData" / "Local"
        return base / "onechat" / "gemini-desktop"
    return (home or Path.home()) / ".onechat" / "gemini-desktop"


def default_helper_cache_dir(home: Path | None = None) -> Path:
    """Return a dedicated OS-private directory for cached native helper binaries.

    Kept independent of configurable desktop_state_dir so a misconfigured state directory
    inside a connected folder cannot supply cached executables before mount verification.
    """
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else (home or Path.home()) / "AppData" / "Local"
        return base / "onechat" / "gemini-desktop-cache"
    return (home or Path.home()) / "Library" / "Caches" / "onechat" / "gemini-desktop"


def ensure_private_dir(path: Path, mode: int = 0o700) -> Path:
    from .._private_fs import ensure_private_dir as impl

    return impl(path, mode, is_windows=IS_WINDOWS)


def is_reparse_point_path(path: Path) -> bool:
    from .._private_fs import is_reparse_point_path as impl

    return impl(path, is_windows=IS_WINDOWS)


def open_private_lock(path: Path) -> TextIO:
    from .._private_fs import open_private_lock as impl

    return impl(
        path,
        is_windows=IS_WINDOWS,
        ctypes_mod=ctypes,
        msvcrt_mod=globals().get("msvcrt"),
    )


def acquire_file_lock(handle: TextIO, *, non_blocking: bool = False) -> None:
    from .._private_fs import acquire_file_lock as impl

    return impl(
        handle, non_blocking=non_blocking, is_windows=IS_WINDOWS, msvcrt_mod=globals().get("msvcrt")
    )


def release_file_lock(handle: TextIO) -> None:
    from .._private_fs import release_file_lock as impl

    return impl(handle, is_windows=IS_WINDOWS, msvcrt_mod=globals().get("msvcrt"))


def is_pid_alive(pid: int) -> bool:
    from .._private_fs import is_pid_alive as impl

    return impl(pid, is_windows=IS_WINDOWS, ctypes_mod=ctypes)


def hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return subprocess flags that isolate the child group and hide console windows."""
    if IS_WINDOWS:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}
    return {"start_new_session": True}


def gemini_app_installed() -> bool:
    """Return True if the native Gemini Desktop app appears installed on this OS."""
    if IS_MACOS:
        return Path("/Applications/Gemini.app").exists()
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return (base / "Google" / "Gemini" / "Gemini.exe").is_file()
    return False


def supported_platform() -> bool:
    """Return True on macOS or Windows where native Gemini Desktop helpers exist."""
    return IS_MACOS or IS_WINDOWS


def _windows_handle_identity(dll: Any, handle: Any) -> tuple[int, tuple[int, int]]:
    """Read (nNumberOfLinks, (volume_serial, file_index)) directly from an open HANDLE."""
    from .._private_fs import windows_handle_identity

    return windows_handle_identity(dll, handle, ctypes_mod=ctypes)


def _open_windows_private_lock(path: Path) -> TextIO:
    """Open or create a regular Windows lock via CreateFileW without following reparse points."""
    from .._private_fs import open_windows_private_lock

    return open_windows_private_lock(path, ctypes_mod=ctypes, msvcrt_mod=globals().get("msvcrt"))


@contextlib.contextmanager
def windows_file_handle(
    path: Path, *, directory: bool
) -> Iterator[tuple[int | None, tuple[int, int]]]:
    """Open the entry itself, reject reparse points and deny replacement while in use."""
    from ctypes import wintypes as w

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    dll.CreateFileW.restype = w.HANDLE
    dll.GetFileInformationByHandleEx.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    dll.GetFileInformationByHandleEx.restype = w.BOOL
    dll.CloseHandle.argtypes = [w.HANDLE]
    dll.CloseHandle.restype = w.BOOL
    # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, OPEN_EXISTING.
    # Directories deny FILE_SHARE_DELETE (3) to block rename/junction swap; result files allow
    # R|W|D sharing (7) so polling never triggers ERROR_SHARING_VIOLATION on the writer or cleanup.
    handle = dll.CreateFileW(
        str(path),
        0x80 if directory else 0x80000000,
        3 if directory else 7,
        None,
        3,
        0x02200000,
        None,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    fd = None
    try:
        info = (w.DWORD * 2)()  # FileAttributeTagInfo
        if not dll.GetFileInformationByHandleEx(handle, 9, info, ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info[0] & 0x400 or bool(info[0] & 0x10) != directory:
            raise ValueError("refusing reparse point or incorrect file type")
        nlinks, identity = _windows_handle_identity(dll, handle)
        if not directory and nlinks != 1:
            raise ValueError("refusing linked result file")
        if not directory:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        yield fd, identity
    finally:
        if fd is None:
            dll.CloseHandle(handle)
        else:
            os.close(fd)


def isolated_command(argv: list[str]) -> list[str]:
    """Start Windows children only after their supervisor is inside a kill-on-close job."""
    if IS_WINDOWS:
        return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), *argv]
    return argv


def _run_in_job() -> int:
    from ctypes import wintypes as w

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
    dll.CreateJobObjectW.restype = w.HANDLE
    dll.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    dll.SetInformationJobObject.restype = w.BOOL
    dll.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    dll.AssignProcessToJobObject.restype = w.BOOL
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, LimitFlags follows two LARGE_INTEGERs.
    size = 144 if ctypes.sizeof(w.HANDLE) == 8 else 112
    limits = ctypes.create_string_buffer(size)
    w.DWORD.from_buffer(limits, 16).value = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = dll.CreateJobObjectW(None, None)
    if (
        not job
        or not dll.SetInformationJobObject(job, 9, limits, size)
        or not (dll.AssignProcessToJobObject(job, w.HANDLE(-1)))
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    # Only this supervisor owns the non-inherited job handle. OS closes it at exit.
    return subprocess.run(
        sys.argv[1:],
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=sys.stderr,
    ).returncode


if __name__ == "__main__" and IS_WINDOWS:
    sys.exit(_run_in_job())

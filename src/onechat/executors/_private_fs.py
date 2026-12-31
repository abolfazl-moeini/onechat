"""Shared private filesystem and process primitives."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TextIO

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"


def _check_posix_owner(st: os.stat_result, label: str) -> None:
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ValueError(f"refusing {label} owned by another user")


def check_posix_private_stat(st: os.stat_result, label: str) -> None:
    """Verify POSIX ownership and reject group/world-accessible modes (0o077)."""
    if IS_WINDOWS:
        return
    _check_posix_owner(st, label)
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise ValueError(f"refusing insecure {label} permissions")


def apply_windows_private_acl(path: Path, *, is_dir: bool = False, ctypes_mod: Any = None) -> None:
    """Apply a protected user+SYSTEM-only DACL on Windows to block shared parent ACLs."""
    ct = ctypes if ctypes_mod is None else ctypes_mod
    from ctypes import wintypes as w

    k32 = ct.WinDLL("kernel32", use_last_error=True)
    adv = ct.WinDLL("advapi32", use_last_error=True)
    k32.GetCurrentProcess.restype = w.HANDLE
    k32.CloseHandle.argtypes = [w.HANDLE]
    k32.CloseHandle.restype = w.BOOL
    k32.LocalFree.argtypes = [w.HLOCAL]
    k32.LocalFree.restype = w.HLOCAL
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ct.POINTER(w.HANDLE)]
    adv.OpenProcessToken.restype = w.BOOL
    adv.GetTokenInformation.argtypes = [
        w.HANDLE,
        ctypes.c_int,
        w.LPVOID,
        w.DWORD,
        ct.POINTER(w.DWORD),
    ]
    adv.GetTokenInformation.restype = w.BOOL
    adv.ConvertSidToStringSidW.argtypes = [w.LPVOID, ct.POINTER(w.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = w.BOOL
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR,
        w.DWORD,
        ct.POINTER(w.LPVOID),
        ct.POINTER(w.DWORD),
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    adv.GetSecurityDescriptorDacl.argtypes = [
        w.LPVOID,
        ct.POINTER(w.BOOL),
        ct.POINTER(w.LPVOID),
        ct.POINTER(w.BOOL),
    ]
    adv.GetSecurityDescriptorDacl.restype = w.BOOL
    adv.SetNamedSecurityInfoW.argtypes = [
        w.LPWSTR,
        ctypes.c_int,
        w.DWORD,
        w.LPVOID,
        w.LPVOID,
        w.LPVOID,
        w.LPVOID,
    ]
    adv.SetNamedSecurityInfoW.restype = w.DWORD

    token = w.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ct.byref(token)):
        raise ct.WinError(ct.get_last_error())
    sid_str = w.LPWSTR()
    sd = w.LPVOID()
    try:
        needed = w.DWORD(0)
        adv.GetTokenInformation(token, 1, None, 0, ct.byref(needed))
        if not needed.value:
            raise ct.WinError(ct.get_last_error())
        buf = ct.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, 1, buf, needed.value, ct.byref(needed)):
            raise ct.WinError(ct.get_last_error())
        user_sid_ptr = ct.cast(buf, ct.POINTER(w.LPVOID)).contents
        if not adv.ConvertSidToStringSidW(user_sid_ptr, ct.byref(sid_str)):
            raise ct.WinError(ct.get_last_error())
        sid = sid_str.value
        inherit = "OICI" if is_dir else ""
        sddl = f"D:P(A;{inherit};FA;;;{sid})(A;{inherit};FA;;;SY)"
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ct.byref(sd), None
        ):
            raise ct.WinError(ct.get_last_error())
        present = w.BOOL(0)
        defaulted = w.BOOL(0)
        dacl = w.LPVOID()
        if not adv.GetSecurityDescriptorDacl(
            sd, ct.byref(present), ct.byref(dacl), ct.byref(defaulted)
        ):
            raise ct.WinError(ct.get_last_error())
        # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        err = adv.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, dacl, None)
        if err != 0:
            raise OSError(f"SetNamedSecurityInfoW failed with Win32 error {err}")
    finally:
        if sid_str:
            k32.LocalFree(sid_str)
        if sd:
            k32.LocalFree(sd)
        k32.CloseHandle(token)


def ensure_private_dir(
    path: Path,
    mode: int = 0o700,
    *,
    is_windows: bool | None = None,
    ctypes_mod: Any = None,
) -> Path:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    if is_reparse_point_path(path, is_windows=is_windows):
        raise ValueError("refusing linked private directory")
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    if is_reparse_point_path(path, is_windows=is_windows):
        raise ValueError("refusing linked private directory")
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("refusing non-directory private path")
    if is_windows:
        if IS_WINDOWS or ctypes_mod is not None:
            apply_windows_private_acl(path, is_dir=True, ctypes_mod=ctypes_mod)
    else:
        _check_posix_owner(st, "private directory")
        os.chmod(path, mode, follow_symlinks=False)
    return path


def is_reparse_point_path(path: Path, *, is_windows: bool | None = None) -> bool:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    linked = stat.S_ISLNK(st.st_mode)
    reparse = is_windows and bool(getattr(st, "st_file_attributes", 0) & 0x400)
    return linked or reparse


def windows_handle_identity(
    dll: Any, handle: Any, *, ctypes_mod: Any = None
) -> tuple[int, tuple[int, int]]:
    """Read (nNumberOfLinks, (volume_serial, file_index)) directly from an open HANDLE."""
    ct = ctypes if ctypes_mod is None else ctypes_mod
    from ctypes import wintypes as w

    class _ByHandleFileInfo(ct.Structure):
        _fields_ = [
            ("dwFileAttributes", w.DWORD),
            ("ftCreationTime", w.FILETIME),
            ("ftLastAccessTime", w.FILETIME),
            ("ftLastWriteTime", w.FILETIME),
            ("dwVolumeSerialNumber", w.DWORD),
            ("nFileSizeHigh", w.DWORD),
            ("nFileSizeLow", w.DWORD),
            ("nNumberOfLinks", w.DWORD),
            ("nFileIndexHigh", w.DWORD),
            ("nFileIndexLow", w.DWORD),
        ]

    dll.GetFileInformationByHandle.argtypes = [w.HANDLE, ct.POINTER(_ByHandleFileInfo)]
    dll.GetFileInformationByHandle.restype = w.BOOL
    bhfi = _ByHandleFileInfo()
    if not dll.GetFileInformationByHandle(handle, ct.byref(bhfi)):
        raise ct.WinError(ct.get_last_error())
    file_index = (int(bhfi.nFileIndexHigh) << 32) | int(bhfi.nFileIndexLow)
    return int(bhfi.nNumberOfLinks), (int(bhfi.dwVolumeSerialNumber), file_index)


def open_windows_private_lock(
    path: Path, *, ctypes_mod: Any = None, msvcrt_mod: Any = None
) -> TextIO:
    """Open or create a regular Windows lock via CreateFileW without following reparse points."""
    ct = ctypes if ctypes_mod is None else ctypes_mod
    if msvcrt_mod is None:
        import msvcrt as msvcrt_mod
    from ctypes import wintypes as w

    dll = ct.WinDLL("kernel32", use_last_error=True)
    dll.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    dll.CreateFileW.restype = w.HANDLE
    dll.GetFileInformationByHandleEx.argtypes = [w.HANDLE, ct.c_int, w.LPVOID, w.DWORD]
    dll.GetFileInformationByHandleEx.restype = w.BOOL
    dll.CloseHandle.argtypes = [w.HANDLE]
    dll.CloseHandle.restype = w.BOOL
    # GENERIC_READ|GENERIC_WRITE (0xC0000000), FILE_SHARE_READ|WRITE (3), OPEN_ALWAYS (4),
    # FILE_FLAG_OPEN_REPARSE_POINT (0x00200000)
    handle = dll.CreateFileW(str(path), 0xC0000000, 3, None, 4, 0x00200000, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    fd = None
    try:
        info = (w.DWORD * 2)()  # FileAttributeTagInfo
        if not dll.GetFileInformationByHandleEx(handle, 9, info, ct.sizeof(info)):
            raise ct.WinError(ct.get_last_error())
        if info[0] & 0x400 or info[0] & 0x10:
            raise ValueError("refusing reparse point or directory lock file")
        nlinks, _ = windows_handle_identity(dll, handle, ctypes_mod=ct)
        if nlinks != 1:
            raise ValueError("refusing linked lock file")
        raw_fd = msvcrt_mod.open_osfhandle(handle, os.O_RDWR | getattr(os, "O_BINARY", 0))
        if raw_fd < 0:
            raise OSError("open_osfhandle failed")
        fd = raw_fd
        return os.fdopen(fd, "r+", encoding="utf-8")
    except BaseException:
        if fd is None:
            dll.CloseHandle(handle)
        else:
            os.close(fd)
        raise


def open_private_lock(
    path: Path,
    *,
    is_windows: bool | None = None,
    ctypes_mod: Any = None,
    msvcrt_mod: Any = None,
) -> TextIO:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    if is_windows:
        return open_windows_private_lock(path, ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod)
    if is_reparse_point_path(path, is_windows=False):
        raise ValueError("refusing linked lock file")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("refusing linked or special lock file")
        _check_posix_owner(st, "lock file")
        if is_reparse_point_path(path, is_windows=False):
            raise ValueError("refusing linked lock file")
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "r+", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _windows_lock(handle: TextIO, mode: int, msvcrt_mod: Any) -> None:
    pos = handle.tell()
    try:
        if not os.fstat(handle.fileno()).st_size:
            handle.seek(0)
            handle.write("0")
            handle.flush()
        handle.seek(0)
        msvcrt_mod.locking(handle.fileno(), mode, 1)
    finally:
        handle.seek(pos)


def acquire_file_lock(
    handle: TextIO,
    *,
    non_blocking: bool = False,
    is_windows: bool | None = None,
    msvcrt_mod: Any = None,
) -> None:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    if is_windows:
        if msvcrt_mod is None:
            import msvcrt as msvcrt_mod
        mode = msvcrt_mod.LK_NBLCK if non_blocking else msvcrt_mod.LK_LOCK
        try:
            _windows_lock(handle, mode, msvcrt_mod)
        except OSError as exc:
            if non_blocking and exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                raise BlockingIOError(errno.EAGAIN, "lock is held by another process") from exc
            raise
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0))


def release_file_lock(
    handle: TextIO, *, is_windows: bool | None = None, msvcrt_mod: Any = None
) -> None:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    if is_windows:
        if msvcrt_mod is None:
            import msvcrt as msvcrt_mod
        with contextlib.suppress(OSError):
            _windows_lock(handle, msvcrt_mod.LK_UNLCK, msvcrt_mod)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def is_pid_alive(pid: int, *, is_windows: bool | None = None, ctypes_mod: Any = None) -> bool:
    is_windows = IS_WINDOWS if is_windows is None else is_windows
    if pid <= 0 or pid > (0xFFFFFFFF if is_windows else 0x7FFFFFFF):
        return False
    if is_windows:
        ctypes_mod = ctypes if ctypes_mod is None else ctypes_mod
        dll = ctypes_mod.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.argtypes = [ctypes_mod.c_uint32, ctypes_mod.c_int, ctypes_mod.c_uint32]
        dll.OpenProcess.restype = ctypes_mod.c_void_p
        dll.WaitForSingleObject.argtypes = [ctypes_mod.c_void_p, ctypes_mod.c_uint32]
        dll.WaitForSingleObject.restype = ctypes_mod.c_uint32
        dll.CloseHandle.argtypes = [ctypes_mod.c_void_p]
        dll.CloseHandle.restype = ctypes_mod.c_int
        handle = dll.OpenProcess(0x00100000, False, pid)
        if not handle:
            return ctypes_mod.get_last_error() == 5
        try:
            return dll.WaitForSingleObject(handle, 0) == 258
        finally:
            dll.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def paths_overlap(a: Path, b: Path) -> bool:
    pa = Path(os.path.normcase(os.path.realpath(a)))
    pb = Path(os.path.normcase(os.path.realpath(b)))
    return pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa)


def write_private_text_atomic(
    path: Path,
    text: str,
    *,
    mode: int = 0o600,
    newline: str | None = None,
    ctypes_mod: Any = None,
) -> None:
    if is_reparse_point_path(path) or is_reparse_point_path(path.parent):
        raise ValueError("refusing linked private file path")
    ensure_private_dir(path.parent, 0o700, ctypes_mod=ctypes_mod)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if IS_WINDOWS or ctypes_mod is not None:
            apply_windows_private_acl(tmp, is_dir=False, ctypes_mod=ctypes_mod)
        if is_reparse_point_path(path) or is_reparse_point_path(path.parent):
            raise ValueError("refusing linked private file path")
        for attempt in range(3):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 2:
                    raise
                time.sleep(0.02)
        if os.name != "nt":
            os.chmod(path, mode)
    finally:
        tmp.unlink(missing_ok=True)


def write_private_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    write_private_text_atomic(path, serialized, mode=0o600)

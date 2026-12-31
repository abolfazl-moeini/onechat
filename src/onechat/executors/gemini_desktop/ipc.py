"""Hardened filesystem IPC handoff (<mount>/.onechat-gemini-ipc/<turn_id>/)."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .win_compat import IS_WINDOWS, is_reparse_point_path, windows_file_handle

IPC_DIR_NAME = ".onechat-gemini-ipc"
MAX_DESKTOP_TEXT_CHARS = 4 * 1024 * 1024


@dataclass(frozen=True)
class TurnIPC:
    mount_dir: Path
    ipc_root: Path
    turn_dir: Path
    prompt_path: Path
    result_path: Path
    turn_id: str
    root_dev_ino: tuple[int, int]
    turn_dev_ino: tuple[int, int]

    @property
    def done_marker(self) -> str:
        return f"DONE:{self.turn_id}"

    @property
    def rel_prompt(self) -> str:
        return self.prompt_path.relative_to(self.mount_dir).as_posix()

    @property
    def rel_result(self) -> str:
        return self.result_path.relative_to(self.mount_dir).as_posix()


@contextlib.contextmanager
def _directory(
    path: Path, parent: int | None = None, expected: tuple[int, int] | None = None
) -> Iterator[tuple[int | None, tuple[int, int]]]:
    """Pin a real directory for the entire operation, including child opens."""
    with contextlib.ExitStack() as stack:
        if IS_WINDOWS:
            # No FILE_SHARE_DELETE. A pinned ancestor cannot become a junction by rename.
            if is_reparse_point_path(path):
                raise ValueError("refusing symlink or reparse point directory")
            _, identity = stack.enter_context(windows_file_handle(path, directory=True))
            fd = None
        else:
            name = path if parent is None else path.name
            try:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            except OSError as exc:
                if is_reparse_point_path(path):
                    raise ValueError("refusing symlink or reparse point directory") from exc
                raise
            stack.callback(os.close, fd)
            st = os.fstat(fd)
            identity = st.st_dev, st.st_ino
            if parent is not None and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
                raise ValueError("unsafe IPC directory permissions")
        if expected is not None and identity != expected:
            raise ValueError("IPC directory identity changed")
        yield fd, identity


def _relative(path: Path, fd: int | None) -> Path | str:
    return path if fd is None else path.name


def create_turn_ipc(mount_dir: Path, workdir: Path, turn_id: str, prompt: str) -> TurnIPC:
    """Create a fresh private turn. Never adopt a pre-existing turn or prompt."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", turn_id):
        raise ValueError("invalid desktop turn ID")
    if not mount_dir.is_absolute() or is_reparse_point_path(mount_dir):
        raise ValueError("invalid or symlinked mount")
    mount = mount_dir.resolve(strict=True)
    work = workdir.resolve(strict=True)
    if not work.is_dir() or not work.is_relative_to(mount):
        raise ValueError("workdir is outside mount or unavailable")
    rel_work = work.relative_to(mount).as_posix()
    if any(c in rel_work for c in "\r\n`"):
        raise ValueError("unsafe project directory name")
    root = mount / IPC_DIR_NAME
    turn = root / turn_id
    with _directory(mount) as (mfd, _):
        with contextlib.suppress(FileExistsError):
            os.mkdir(_relative(root, mfd), 0o700, dir_fd=mfd)
        with _directory(root, mfd) as (rfd, root_id):
            os.mkdir(_relative(turn, rfd), 0o700, dir_fd=rfd)
            try:
                with _directory(turn, rfd) as (tfd, turn_id_pair):
                    ipc = TurnIPC(
                        mount,
                        root,
                        turn,
                        turn / "prompt.md",
                        turn / "result.md",
                        turn_id,
                        root_id,
                        turn_id_pair,
                    )
                    body = _build_prompt_file(
                        rel_work=rel_work,
                        result_rel=ipc.rel_result,
                        done_marker=ipc.done_marker,
                        prompt=prompt,
                    )
                    _write_file_no_follow(ipc.prompt_path, body, dir_fd=tfd)
                    try:
                        _check_identity(root, root_id)
                        _check_identity(turn, turn_id_pair)
                    except BaseException:
                        _remove_files(ipc, tfd, prompt_only=True)
                        raise
            except BaseException:
                with contextlib.suppress(OSError):
                    os.rmdir(_relative(turn, rfd), dir_fd=rfd)
                raise
    return ipc


def _check_identity(path: Path, expected: tuple[int, int]) -> None:
    st = path.lstat()
    if (st.st_dev, st.st_ino) != expected or is_reparse_point_path(path):
        raise ValueError("IPC directory identity changed")


def _write_file_no_follow(path: Path, text: str, *, dir_fd: int | None = None) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(_relative(path, dir_fd), flags, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(_relative(path, dir_fd), dir_fd=dir_fd)
        raise


def _build_prompt_file(*, rel_work: str, result_rel: str, done_marker: str, prompt: str) -> str:
    work_label = rel_work if rel_work not in ("", ".") else "<mounted root>"
    return (
        f"# Task Context\n"
        f"- Target project directory (relative to mounted root): `{work_label}`\n"
        f"- Output file (relative to mounted root): `{result_rel}`\n"
        f"- Completion sentinel (must be the final non-empty line): `{done_marker}`\n\n"
        f"# User Task\n"
        f"{prompt.rstrip()}\n\n"
        f"# Delivery Contract\n"
        f"Complete all requested file reads, edits, and checks FIRST. "
        f"Only after every file modification is saved to disk, write your complete Markdown "
        f"response to `{result_rel}` (UTF-8), ending with the exact line:\n"
        f"`{done_marker}`\n"
    )


def build_wrapper_prompt(ipc: TurnIPC) -> str:
    """Short wrapper sent via AX/UIA so the real prompt stays out of argv and clipboard."""
    return (
        f"Read `{ipc.rel_prompt}` completely and execute all steps described in it. "
        f"Only after all file edits are saved to disk, write the final Markdown response to "
        f"`{ipc.rel_result}` ending with the exact line `{ipc.done_marker}`."
    )


@contextlib.contextmanager
def _result_fd(path: Path, parent: int | None) -> Iterator[int]:
    if IS_WINDOWS:
        with windows_file_handle(path, directory=False) as (fd, _):
            yield fd
    else:
        name = _relative(path, parent)
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("refusing symlink or special result file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not os.path.samestat(before, os.fstat(fd)):
                raise ValueError("result file changed during open")
            yield fd
        finally:
            os.close(fd)


def read_completed_result(ipc: TurnIPC) -> str | None:
    """Only accept a stable, bounded UTF-8 response with one exact final sentinel."""
    limit = MAX_DESKTOP_TEXT_CHARS * 4
    with (
        _directory(ipc.ipc_root, expected=ipc.root_dev_ino) as (rfd, _),
        _directory(ipc.turn_dir, rfd, ipc.turn_dev_ino) as (tfd, _),
    ):
        try:
            with _result_fd(ipc.result_path, tfd) as fd:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError("refusing linked or special result file")
                if st.st_size > limit:
                    raise ValueError("result.md exceeded maximum allowed size")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(limit + 1)
                if len(raw) != st.st_size or os.fstat(fd).st_mtime_ns != st.st_mtime_ns:
                    return None
                _check_identity(ipc.ipc_root, ipc.root_dev_ino)
                _check_identity(ipc.turn_dir, ipc.turn_dev_ino)
        except FileNotFoundError:
            return None
        except PermissionError as exc:
            if getattr(exc, "winerror", None) == 32:
                return None  # sharing violation while the writer still owns result.md
            raise
    marker = ipc.done_marker
    raw = raw.replace(b"\r\n", b"\n").rstrip(b"\n")
    if raw.rpartition(b"\n")[2] != marker.encode():
        return None
    body = raw.decode("utf-8").rpartition("\n")[0].rstrip()
    if not body or len(body) > MAX_DESKTOP_TEXT_CHARS or marker in body:
        raise ValueError("invalid, oversized or ambiguous Gemini Desktop response")
    return body


def _remove_files(ipc: TurnIPC, tfd: int | None, *, prompt_only: bool = False) -> None:
    for path in (ipc.prompt_path,) if prompt_only else (ipc.prompt_path, ipc.result_path):
        with contextlib.suppress(OSError):
            os.unlink(_relative(path, tfd), dir_fd=tfd)


def _remove_macos_finder_meta(ipc_root: Path, rfd: int | None) -> None:
    if sys.platform != "darwin":
        return
    with contextlib.suppress(OSError):
        entries = os.listdir(rfd if rfd is not None else ipc_root)
        if entries == [".DS_Store"]:
            target = _relative(ipc_root / ".DS_Store", rfd)
            st = os.stat(target, dir_fd=rfd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                os.unlink(target, dir_fd=rfd)


def cleanup_turn_ipc(ipc: TurnIPC) -> None:
    """Unlink just our files, never recursively traverse model-controlled content."""
    with contextlib.suppress(OSError, ValueError):
        with _directory(ipc.ipc_root, expected=ipc.root_dev_ino) as (rfd, _):
            with _directory(ipc.turn_dir, rfd, ipc.turn_dev_ino) as (tfd, _):
                _remove_files(ipc, tfd)
            _check_identity(ipc.turn_dir, ipc.turn_dev_ino)
            os.rmdir(_relative(ipc.turn_dir, rfd), dir_fd=rfd)
            _remove_macos_finder_meta(ipc.ipc_root, rfd)
        _check_identity(ipc.ipc_root, ipc.root_dev_ino)
        ipc.ipc_root.rmdir()

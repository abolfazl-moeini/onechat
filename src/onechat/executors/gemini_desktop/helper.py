"""Cross-platform native helper compilation and async execution (macOS Swift / Windows C#)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...redact import redact_diagnostic
from ...transport import ErrorKind
from .win_compat import (
    IS_MACOS,
    IS_WINDOWS,
    acquire_file_lock,
    ensure_private_dir,
    gemini_app_installed,
    hidden_subprocess_kwargs,
    is_reparse_point_path,
    isolated_command,
    open_private_lock,
    release_file_lock,
    supported_platform,
)

PACKAGE_DIR = Path(__file__).resolve().parent
NATIVE_MAC_DIR = PACKAGE_DIR / "native"
NATIVE_WIN_DIR = PACKAGE_DIR / "native_win"

SWIFT_SOURCES = (
    "Models.swift",
    "UISelectors.swift",
    "AccountAndFolders.swift",
    "AXCore.swift",
    "WindowAndSidebar.swift",
    "Submission.swift",
    "PolicyAndConfirm.swift",
    "Main.swift",
)
CSHARP_SOURCES = (
    "Models.cs",
    "UISelectors.cs",
    "AccountAndFolders.cs",
    "UiaCore.cs",
    "WindowAndSidebar.cs",
    "Submission.cs",
    "PolicyAndConfirm.cs",
    "Program.cs",
)

_MAC_SWIFTC_CANDIDATES = (
    "/var/db/xcode_select_link/usr/bin/swiftc",
    "/Library/Developer/CommandLineTools/usr/bin/swiftc",
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc",
    "/Applications/Xcode.app/Contents/Developer/usr/bin/swiftc",
)

_EXIT_MISSING_ACCESSIBILITY = 10
_EXIT_APP_UNAVAILABLE = 11


@dataclass(frozen=True)
class HelperResult:
    ok: bool
    code: int
    data: dict[str, Any]
    error: str = ""
    raw_stderr: str = ""


def resolve_compiler() -> str | None:
    """Locate a working native compiler: swiftc on macOS, .NET 4.8 csc.exe on Windows."""
    if IS_WINDOWS:
        sys_root = os.getenv("SYSTEMROOT") or os.getenv("SystemRoot") or r"C:\Windows"  # noqa: SIM112
        for sub in (
            Path("Microsoft.NET") / "Framework64" / "v4.0.30319" / "csc.exe",
            Path("Microsoft.NET") / "Framework" / "v4.0.30319" / "csc.exe",
        ):
            cand = Path(sys_root) / sub
            if cand.is_file():
                return str(cand)
        return None
    if IS_MACOS:
        swiftc = shutil.which("swiftc")
        if not swiftc:
            return None
        if os.path.normpath(swiftc) != "/usr/bin/swiftc":
            return swiftc
        dev_dir = os.environ.get("DEVELOPER_DIR", "").strip()
        if dev_dir:
            base = Path(dev_dir)
            if (base / "usr" / "bin" / "swiftc").is_file() or (
                base / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin" / "swiftc"
            ).is_file():
                return swiftc
        for cand in _MAC_SWIFTC_CANDIDATES:
            if os.path.isfile(cand):
                return swiftc
    return None


def compute_source_digest() -> str:
    """Compute a deterministic SHA-256 digest of the active OS native helper sources."""
    h = hashlib.sha256()
    if IS_WINDOWS:
        src_dir, sources = NATIVE_WIN_DIR, CSHARP_SOURCES
    else:
        src_dir, sources = NATIVE_MAC_DIR, SWIFT_SOURCES
    for name in sources:
        path = src_dir / name
        h.update(name.encode("utf-8"))
        h.update(b"\x00")
        h.update(path.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def helper_binary_path(state_dir: Path) -> Path:
    # A running Windows executable cannot be replaced in place.
    name = (
        f"onechat-gemini-uia-{compute_source_digest()[:16]}.exe"
        if IS_WINDOWS
        else "onechat-gemini-ax"
    )
    return state_dir / "bin" / name


def _stamp_path(bin_path: Path) -> Path:
    return bin_path.with_suffix(bin_path.suffix + ".sha256")


def _matches_host_arch(bin_path: Path) -> bool:
    if not IS_MACOS:
        return True
    host_arch = platform.machine()
    lipo = shutil.which("lipo")
    if not host_arch or not lipo:
        return True
    try:
        proc = subprocess.run(
            [lipo, "-archs", str(bin_path)],
            capture_output=True,
            text=True,
            timeout=5,
            env=_environment(),
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if proc.returncode != 0:
        return False
    return host_arch in proc.stdout.split()


def _environment() -> dict[str, str]:
    keys = (
        "HOME",
        "PATH",
        "TMPDIR",
        "TMP",
        "TEMP",
        "SYSTEMROOT",
        "WINDIR",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
        "DEVELOPER_DIR",
        "SDKROOT",
        "LANG",
        "LC_ALL",
    )
    return {k: os.environ[k] for k in keys if k in os.environ}


def _stamp_value(binary: Path, digest: str) -> str:
    with binary.open("rb") as stream:
        return digest + " " + hashlib.file_digest(stream, "sha256").hexdigest()


def is_helper_ready(state_dir: Path) -> bool:
    """Check source and binary digests before using a cached helper."""
    try:
        binary = helper_binary_path(state_dir)
        stamp = _stamp_path(binary)
        if any(is_reparse_point_path(p) for p in (state_dir, binary.parent, binary, stamp)):
            return False
        if not binary.is_file() or not stamp.is_file() or stamp.stat().st_size > 160:
            return False
        return stamp.read_text(encoding="ascii").strip() == _stamp_value(
            binary, compute_source_digest()
        ) and _matches_host_arch(binary)
    except (OSError, UnicodeError):
        return False


def _compile(cmd: list[str], cancel: threading.Event) -> None:
    with subprocess.Popen(
        isolated_command(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=_environment(),
        **hidden_subprocess_kwargs(),
    ) as proc:
        deadline = time.monotonic() + 180
        try:
            while not cancel.is_set() and time.monotonic() < deadline:
                try:
                    out, _ = proc.communicate(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
                if proc.returncode:
                    detail = redact_diagnostic(out.decode("utf-8", errors="replace"))[:1200]
                    raise RuntimeError(
                        f"native helper compile failed (rc={proc.returncode}): {detail}"
                    )
                return
            raise TimeoutError("native helper build interrupted")
        except BaseException:
            if IS_WINDOWS:
                with contextlib.suppress(OSError):
                    proc.kill()  # closing the supervisor kills all job members
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                    time.sleep(0.1)
                    os.killpg(proc.pid, signal.SIGKILL)
            raise


def ensure_helper_built(state_dir: Path, cancel: threading.Event | None = None) -> Path:
    """Compile the native helper into state_dir/bin if missing or stale (locked, atomic)."""
    if not supported_platform():
        raise RuntimeError(f"gemini_desktop is unsupported on {sys.platform}")
    cancel = cancel or threading.Event()
    if is_reparse_point_path(state_dir):
        raise ValueError("refusing linked desktop state")
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    bin_dir = ensure_private_dir(state_dir / "bin", 0o700)
    bin_path = helper_binary_path(state_dir)
    stamp = _stamp_path(bin_path)
    lock_path = bin_dir / ".build.lock"
    if any(is_reparse_point_path(path) for path in (bin_path, stamp, lock_path)):
        raise ValueError("refusing linked helper cache entry")
    with open_private_lock(lock_path) as lock_fh:
        deadline = time.monotonic() + 180
        while True:
            if cancel.is_set() or time.monotonic() > deadline:
                raise TimeoutError("desktop build lock timed out")
            try:
                acquire_file_lock(lock_fh, non_blocking=True)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                cancel.wait(0.1)
        try:
            if is_helper_ready(state_dir):
                return bin_path
            digest = compute_source_digest()
            compiler = resolve_compiler()
            if not compiler:
                tool = (
                    ".NET Framework 4.8 csc.exe"
                    if IS_WINDOWS
                    else "swiftc (Xcode Command Line Tools)"
                )
                raise RuntimeError(f"native compiler not found: {tool}")
            fd, tmp_name = tempfile.mkstemp(
                prefix=".onechat-gemini-", suffix=bin_path.suffix, dir=bin_dir
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                cmd = _compile_argv(compiler, tmp_path, state_dir)
                _compile(cmd, cancel)
                if cancel.is_set() or digest != compute_source_digest():
                    raise RuntimeError("desktop build cancelled or sources changed")
                if not IS_WINDOWS:
                    os.chmod(tmp_path, 0o700)
                value = _stamp_value(tmp_path, digest)
                os.replace(tmp_path, bin_path)
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="ascii", dir=bin_dir, delete=False
                ) as fh:
                    fh.write(value + "\n")
                try:
                    os.replace(fh.name, stamp)
                finally:
                    Path(fh.name).unlink(missing_ok=True)
            finally:
                if tmp_path.exists():
                    with contextlib.suppress(OSError):
                        tmp_path.unlink()
            return bin_path
        finally:
            release_file_lock(lock_fh)


def _compile_argv(compiler: str, out_path: Path, state_dir: Path) -> list[str]:
    if IS_WINDOWS:
        sources = [str(NATIVE_WIN_DIR / name) for name in CSHARP_SOURCES]
        return [
            compiler,
            "/nologo",
            "/codepage:65001",
            "/optimize+",
            "/platform:anycpu",
            "/target:exe",
            f"/out:{out_path}",
            "/reference:System.dll",
            "/reference:System.Core.dll",
            "/reference:System.Runtime.Serialization.dll",
            "/reference:System.Xml.dll",
            "/reference:System.Web.Extensions.dll",
            *sources,
        ]
    mod_cache = ensure_private_dir(state_dir / "swift-module-cache", 0o700)
    sources = [str(NATIVE_MAC_DIR / name) for name in SWIFT_SOURCES]
    return [
        compiler,
        "-O",
        "-module-cache-path",
        str(mod_cache),
        "-framework",
        "Cocoa",
        "-framework",
        "ApplicationServices",
        "-lsqlite3",
        *sources,
        "-o",
        str(out_path),
    ]


async def _await_uncancellable(coro: Any) -> None:
    """Wait for a bounded cleanup coroutine to finish even under repeated cancellation."""
    task = asyncio.ensure_future(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    with contextlib.suppress(Exception):
        task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _terminate_proc_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate the spawned helper process group cleanly (Invariant #6)."""
    if IS_WINDOWS:
        with contextlib.suppress(OSError):
            proc.kill()  # job handle closes even on forced termination
    else:
        # The process is a session leader. Its group can outlive the original PID.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.sleep(0.15)
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2)


class NativeHelperClient:
    """Thin async wrapper around the compiled macOS AX / Windows UIA helper binary."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir

    def available(self) -> bool:
        if not supported_platform() or not gemini_app_installed():
            return False
        return is_helper_ready(self.state_dir) or resolve_compiler() is not None

    def ensure_binary(self, cancel: threading.Event | None = None) -> Path:
        return ensure_helper_built(self.state_dir, cancel)

    async def call(self, args: list[str], *, timeout_s: float = 30.0) -> HelperResult:
        cancel = threading.Event()
        build = asyncio.create_task(asyncio.to_thread(self.ensure_binary, cancel))
        try:
            bin_path = await asyncio.shield(build)
        except asyncio.CancelledError:
            cancel.set()
            with contextlib.suppress(Exception):
                await build
            raise
        except Exception as exc:
            return HelperResult(False, 1, {}, redact_diagnostic(str(exc)))

        env = _environment()
        env["GEMINI_AGENT_STATE_DIR"] = str(self.state_dir)
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *isolated_command([str(bin_path), *args]),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                **hidden_subprocess_kwargs(),
            )
        )
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:

            async def _cleanup_launch() -> None:
                with contextlib.suppress(Exception):
                    spawned = await launch
                    await _terminate_proc_group(spawned)

            with contextlib.suppress(asyncio.CancelledError):
                await _await_uncancellable(_cleanup_launch())
            raise
        except OSError:
            return HelperResult(False, 1, {}, "could not launch desktop helper")
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except BaseException as exc:
            with contextlib.suppress(asyncio.CancelledError):
                await _await_uncancellable(_terminate_proc_group(proc))
            if isinstance(exc, TimeoutError):
                return HelperResult(False, 124, {}, f"helper timed out after {timeout_s}s")
            raise

        raw_out = stdout_b.decode("utf-8-sig", errors="replace").strip()
        raw_err = redact_diagnostic(stderr_b.decode("utf-8", errors="replace").strip())[:800]
        data = _parse_last_json_object(raw_out)
        if data is None:
            msg = f"helper exited rc={proc.returncode} with non-JSON output"
            return HelperResult(
                ok=False, code=proc.returncode or 1, data={}, error=msg[:800], raw_stderr=raw_err
            )
        code = data.get("code")
        ok = data.get("ok")
        if (
            type(code) is not int
            or type(ok) is not bool
            or code != proc.returncode
            or ok != (code == 0)
        ):
            return HelperResult(False, 1, {}, "inconsistent desktop helper response")
        error = redact_diagnostic(str(data.get("error") or ""))
        return HelperResult(ok=ok, code=code, data=data, error=error, raw_stderr=raw_err)


def _parse_last_json_object(text: str) -> dict[str, Any] | None:
    """Parse the last JSON object line emitted by the native helper."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def classify_helper_error_kind(code: int, error: str) -> ErrorKind:
    """Only an unavailable app or denied accessibility is a backend-wide failure."""
    if code in (_EXIT_MISSING_ACCESSIBILITY, _EXIT_APP_UNAVAILABLE):
        return "structural_local"
    return "runner_local"

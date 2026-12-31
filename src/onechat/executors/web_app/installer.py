"""Native Messaging manifest installation and browser extension export."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from ...executors._private_fs import (
    ensure_private_dir,
    is_reparse_point_path,
    paths_overlap,
    write_private_text_atomic,
)
from .bridge import default_web_state_dir
from .protocol import HOST_NAME

_EXPORT_MARKER = ".onechat-extension-export"

EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")
_BROWSERS = {"chrome", "brave", "edge", "arc", "chromium"}
_MAC_DIRS = {
    "chrome": "Google/Chrome/NativeMessagingHosts",
    "brave": "BraveSoftware/Brave-Browser/NativeMessagingHosts",
    "edge": "Microsoft Edge/NativeMessagingHosts",
    "arc": "Arc/User Data/NativeMessagingHosts",
    "chromium": "Chromium/NativeMessagingHosts",
}
_LINUX_DIRS = {
    "chrome": ".config/google-chrome/NativeMessagingHosts",
    "brave": ".config/BraveSoftware/Brave-Browser/NativeMessagingHosts",
    "edge": ".config/microsoft-edge/NativeMessagingHosts",
    "arc": ".config/arc/NativeMessagingHosts",
    "chromium": ".config/chromium/NativeMessagingHosts",
}
_WIN_KEYS = {
    "chrome": r"SOFTWARE\Google\Chrome\NativeMessagingHosts",
    "edge": r"SOFTWARE\Microsoft\Edge\NativeMessagingHosts",
    "brave": r"SOFTWARE\BraveSoftware\Brave-Browser\NativeMessagingHosts",
    "arc": r"SOFTWARE\Arc\NativeMessagingHosts",
    "chromium": r"SOFTWARE\Chromium\NativeMessagingHosts",
}


def resolve_onechat_command() -> list[str]:
    binary = shutil.which("onechat")
    return [binary] if binary else [sys.executable, "-m", "onechat.cli"]


def _manifest_dir(browser: str, home: Path, platform: str) -> Path:
    if browser not in _BROWSERS:
        raise ValueError(f"unknown browser: {browser}")
    if platform == "darwin":
        return home / "Library/Application Support" / _MAC_DIRS[browser]
    return home / _LINUX_DIRS[browser]


def _write_wrapper(state_dir: Path, command: list[str], is_windows: bool, browser: str) -> Path:
    ensure_private_dir(state_dir, 0o700)
    if is_windows:
        values = [*command, "web", "host", "--state-dir", str(state_dir)]
        if any(any(char in value for char in '\r\n"') for value in values):
            raise ValueError("Windows wrapper arguments cannot contain quotes or newlines")
        escaped = [value.replace("%", "%%") for value in values]
        path = state_dir / f"run-web-host-{browser}.cmd"
        write_private_text_atomic(
            path,
            "@echo off\r\nchcp 65001 >nul\r\n" + " ".join(f'"{v}"' for v in escaped) + " %*\r\n",
            mode=0o700,
            newline="",
        )
    else:
        path = state_dir / f"run-web-host-{browser}.sh"
        write_private_text_atomic(
            path,
            "#!/bin/sh\nexec "
            + shlex.join([*command, "web", "host", "--state-dir", str(state_dir)])
            + ' "$@"\n',
            mode=0o700,
        )
    return path


def _registry_write(key: str, manifest: str) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as handle:
        winreg.SetValueEx(handle, "", 0, winreg.REG_SZ, manifest)


def _registry_delete(key: str) -> None:
    import winreg

    with contextlib.suppress(FileNotFoundError):
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def _registry_installed() -> list[str]:
    import winreg

    found = []
    for browser, key in _WIN_KEYS.items():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key + "\\" + HOST_NAME):
                found.append(browser)
        except OSError:
            continue
    return found


def install_native_host(
    extension_id: str,
    browser: str,
    *,
    home: Path | None = None,
    state_dir: Path | None = None,
    onechat_bin: list[str] | None = None,
    is_windows: bool | None = None,
    registry_writer: Callable[[str, str], None] | None = None,
) -> Path:
    is_windows = sys.platform == "win32" if is_windows is None else is_windows
    if not EXTENSION_ID_RE.fullmatch(extension_id):
        raise ValueError("extension ID must be 32 lowercase letters a through p")
    browser = browser.lower()
    if browser not in _BROWSERS:
        raise ValueError(f"unknown browser: {browser}")
    state = Path(state_dir).expanduser() if state_dir else default_web_state_dir(home)
    if not state.is_absolute():
        raise ValueError("state_dir must be an absolute path")
    state = ensure_private_dir(state, 0o700)
    wrapper = _write_wrapper(state, onechat_bin or resolve_onechat_command(), is_windows, browser)
    manifest = {
        "name": HOST_NAME,
        "description": "onechat browser bridge",
        "path": str(wrapper),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }
    manifest_text = json.dumps(manifest, indent=2) + "\n"
    if is_windows:
        destination = state / f"{HOST_NAME}.{browser}.json"
        write_private_text_atomic(destination, manifest_text, mode=0o600)
        (registry_writer or _registry_write)(
            _WIN_KEYS[browser] + "\\" + HOST_NAME, str(destination)
        )
    else:
        root = home or Path.home()
        destination = _manifest_dir(browser, root, sys.platform) / f"{HOST_NAME}.json"
        _write_manifest_atomic(destination, manifest_text)
    return destination


def _write_manifest_atomic(destination: Path, text: str) -> None:
    import tempfile

    for candidate in (destination, destination.parent):
        if is_reparse_point_path(candidate):
            raise ValueError("refusing linked native host manifest path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_point_path(destination) or is_reparse_point_path(destination.parent):
        raise ValueError("refusing linked native host manifest path")
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    tmp = Path(name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if is_reparse_point_path(destination) or is_reparse_point_path(destination.parent):
            raise ValueError("refusing linked native host manifest path")
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)


def uninstall_native_host(
    browser: str,
    *,
    home: Path | None = None,
    state_dir: Path | None = None,
    is_windows: bool | None = None,
    registry_deleter: Callable[[str], None] | None = None,
) -> bool:
    is_windows = sys.platform == "win32" if is_windows is None else is_windows
    browser = browser.lower()
    if browser not in _BROWSERS:
        raise ValueError(f"unknown browser: {browser}")
    state = Path(state_dir).expanduser() if state_dir else default_web_state_dir(home)
    if not state.is_absolute():
        raise ValueError("state_dir must be an absolute path")
    if is_windows:
        path = state / f"{HOST_NAME}.{browser}.json"
        (registry_deleter or _registry_delete)(_WIN_KEYS[browser] + "\\" + HOST_NAME)
        wrapper = state / f"run-web-host-{browser}.cmd"
    else:
        root = home or Path.home()
        path = _manifest_dir(browser, root, sys.platform) / f"{HOST_NAME}.json"
        wrapper = state / f"run-web-host-{browser}.sh"
    existed = path.exists()
    path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        if not is_reparse_point_path(wrapper):
            wrapper.unlink(missing_ok=True)
    return existed


def installed_hosts(*, home: Path | None = None, registry_reader=None) -> list[str]:
    if sys.platform == "win32":
        return (registry_reader or _registry_installed)()
    root = home or Path.home()
    found = []
    for browser in sorted(_BROWSERS):
        path = _manifest_dir(browser, root, sys.platform) / f"{HOST_NAME}.json"
        if path.exists():
            found.append(browser)
    if registry_reader:
        found.extend(registry_reader())
    return sorted(set(found))


def default_extension_dir(home: Path | None = None) -> Path:
    if sys.platform == "win32":
        if home is not None:
            return home / "AppData" / "Local" / "onechat" / "web-extension"
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "onechat" / "web-extension"
    return (home or Path.home()) / ".onechat" / "web-extension"


def _is_owned_extension_dir(destination: Path) -> bool:
    if (destination / _EXPORT_MARKER).is_file():
        return True
    manifest = destination / "manifest.json"
    if manifest.is_file() and not is_reparse_point_path(manifest):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            return isinstance(data, dict) and str(data.get("name", "")).lower() == (
                "onechat web bridge"
            )
        except (OSError, ValueError):
            return False
    return False


def _iter_source_rel_files(source_dir: Path) -> set[str]:
    files: set[str] = set()
    for item in source_dir.rglob("*"):
        if (
            item.is_file()
            and item.name != ".DS_Store"
            and "__pycache__" not in item.parts
            and not item.name.endswith(".pyc")
        ):
            files.add(item.relative_to(source_dir).as_posix())
    return files


def _read_owned_file_list(destination: Path) -> set[str] | None:
    marker = destination / _EXPORT_MARKER
    if not marker.is_file() or is_reparse_point_path(marker):
        return None
    try:
        raw = marker.read_text(encoding="utf-8").strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("files"), list):
                return {str(x) for x in data["files"] if isinstance(x, str)}
    except (OSError, ValueError):
        return None
    return set()


def _has_unmanaged_contents(destination: Path, source_dir: Path) -> bool:
    allowed = _iter_source_rel_files(source_dir) | {_EXPORT_MARKER}
    prev_files = _read_owned_file_list(destination)
    if prev_files is not None:
        allowed |= prev_files
    for item in destination.rglob("*"):
        if is_reparse_point_path(item):
            return True
        if item.is_file():
            if item.name == ".DS_Store":
                continue
            if item.relative_to(destination).as_posix() not in allowed:
                return True
    return False


def export_extension_dir(dest: Path | None = None, *, source: Path | None = None) -> Path:
    source_dir = Path(source) if source is not None else Path(__file__).parent / "extension"
    if not source_dir.is_dir() or not (source_dir / "manifest.json").is_file():
        raise FileNotFoundError(f"bundled extension source missing: {source_dir}")
    if dest is None:
        dest = default_extension_dir()
    destination = Path(dest).expanduser()
    if is_reparse_point_path(destination) or is_reparse_point_path(destination.parent):
        raise ValueError("refusing linked extension export destination")
    resolved_dest = destination.resolve(strict=False)
    if resolved_dest == resolved_dest.parent or resolved_dest == Path.home().resolve(strict=False):
        raise ValueError("refusing filesystem root or home directory as extension destination")
    if paths_overlap(source_dir, destination):
        raise ValueError("extension export destination overlaps bundled source")
    if destination.exists():
        if not destination.is_dir():
            raise ValueError("extension export destination is not a directory")
        if any(destination.iterdir()):
            if not _is_owned_extension_dir(destination):
                raise ValueError("refusing to overwrite non-empty directory not managed by onechat")
            if _has_unmanaged_contents(destination, source_dir):
                raise ValueError("refusing to overwrite directory containing unmanaged files")
    destination.parent.mkdir(parents=True, exist_ok=True)
    import secrets
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix=".onechat-ext-", dir=destination.parent))
    backup: Path | None = None
    try:
        shutil.copytree(
            source_dir,
            stage,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc"),
        )
        exported = sorted(_iter_source_rel_files(stage))
        (stage / _EXPORT_MARKER).write_text(
            json.dumps({"managed_by": "onechat-web-bridge", "files": exported}) + "\n",
            encoding="utf-8",
        )
        if destination.exists():
            backup = destination.parent / f".onechat-ext-bak-{secrets.token_hex(6)}"
            os.replace(destination, backup)
        os.replace(stage, destination)
    except BaseException:
        if backup is not None and backup.exists() and not destination.exists():
            with contextlib.suppress(OSError):
                os.replace(backup, destination)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    return destination

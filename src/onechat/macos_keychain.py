"""Adapted from alook (Apache-2.0). Opt-in macOS Keychain helpers for Claude profiles."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import unicodedata
from pathlib import Path


def claude_keychain_service_name(
    config_dir: str | Path | None, *, default_home: Path | None = None
) -> str:
    if config_dir is None or not str(config_dir).strip():
        return "Claude Code-credentials"
    home = (default_home or Path.home()).expanduser().resolve()
    if Path(str(config_dir)).expanduser().resolve() == (home / ".claude").resolve():
        return "Claude Code-credentials"
    normalized = unicodedata.normalize("NFC", str(config_dir).strip())
    suffix = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{suffix}"


def decode_mac_keychain_secret(raw: str) -> str:
    trimmed = raw.strip()
    if not trimmed or trimmed.startswith("{") or len(trimmed) % 2:
        return trimmed
    try:
        decoded = bytes.fromhex(trimmed).decode("utf-8", errors="strict").lstrip()
    except ValueError:
        return trimmed
    return decoded if decoded.startswith("{") else trimmed


def read_mac_keychain(service: str, *, timeout_s: float = 5.0) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None

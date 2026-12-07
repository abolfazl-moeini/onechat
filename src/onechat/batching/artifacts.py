"""Artifact GC for downloaded batch JSONL files (SQLite job rows are preserved)."""

from __future__ import annotations

import contextlib
from pathlib import Path


def gc_artifacts(artifact_dir: Path, *, now_ts: float, older_than_s: float) -> int:
    """Delete raw JSONL files older than ``older_than_s`` and return the removal count."""
    if not artifact_dir.exists():
        return 0
    cutoff = now_ts - older_than_s
    removed = 0
    for path in artifact_dir.rglob("*.jsonl"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
    return removed

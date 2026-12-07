"""Rule 6 budget guard for the batching package (<=300 lines/file, <=40 lines/function)."""

from __future__ import annotations

import ast
from pathlib import Path


def _batching_files() -> list[Path]:
    root = Path(__file__).resolve().parents[2] / "src" / "onechat" / "batching"
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def test_batching_files_stay_within_300_lines() -> None:
    oversized = {
        str(path.relative_to(path.parents[4])): len(path.read_text(encoding="utf-8").splitlines())
        for path in _batching_files()
        if len(path.read_text(encoding="utf-8").splitlines()) > 300
    }
    assert oversized == {}


def test_batching_functions_stay_within_40_lines() -> None:
    oversized: dict[str, int] = {}
    for path in _batching_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                size = node.end_lineno - node.lineno + 1
                if size > 40:
                    oversized[f"{path.name}:{node.name}"] = size
    assert oversized == {}

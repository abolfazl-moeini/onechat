"""Fixture-capture sanitizer tests (H-12 / M-48).

The capture script is the documented way to turn a live CLI run into a committed
fixture, so anything it fails to sanitize ends up in git. These tests are the
adversarial counterpart to `scripts/capture_cli.py`.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "capture_cli.py"


@pytest.fixture(scope="module")
def capture() -> ModuleType:
    spec = importlib.util.spec_from_file_location("capture_cli_under_test", str(SCRIPT))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_sanitize_masks_provider_tokens_home_email_and_configured_values(capture) -> None:
    home = "/Users/real-person"
    secret = "opaque-credential-9876"
    text = (
        f"token sk-proj-abcdefghijklmnopqrstuvwxyz "
        f"ghp_abcdefghijklmnopqrstuvwxyz012345 "
        f"key {secret} at {home}/Dev/repo from dev@example.com"
    )
    out = capture.sanitize(text, home, capture.make_redactor([], extra_values=[secret]))

    assert "sk-proj-" not in out
    assert "ghp_" not in out
    assert secret not in out
    assert home not in out
    assert "$HOME/Dev/repo" in out
    assert "dev@example.com" not in out


def test_sanitize_masks_extra_roots(capture) -> None:
    """M-48: temp-dir paths leak the machine layout just like home paths do."""
    out = capture.sanitize(
        "wrote /tmp/onechat-capture-123/out.json", "/home/u", extra_roots=["/tmp"]
    )
    assert "/tmp/onechat-capture-123" not in out
    assert "$ROOT/onechat-capture-123" in out


def test_sanitize_obj_masks_secret_looking_keys(capture) -> None:
    """M-48: values were sanitized but JSON keys could still carry a credential."""
    secret = "opaque-credential-key"
    out = capture.sanitize_obj(
        {secret: "value"},
        "/home/u",
        capture.make_redactor([], extra_values=[secret]),
    )
    assert secret not in next(iter(out))
    assert next(iter(out)) == "[REDACTED]"


def test_write_fixtures_sanitizes_extra_roots_and_rejects_symlink_escape(capture, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    result = subprocess.CompletedProcess(
        args=["demo"], returncode=0, stdout=f"built in {project}/out\n", stderr=""
    )
    capture.write_fixtures(
        tmp_path / "fixtures",
        "demo",
        "case",
        ["demo"],
        result,
        1.0,
        "/home/u",
        extra_roots=[str(project)],
    )
    persisted = (tmp_path / "fixtures" / "demo" / "case.jsonl").read_text(encoding="utf-8")
    assert str(project) not in persisted

    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "fixtures" / "evil").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        capture.write_fixtures(
            tmp_path / "fixtures", "evil", "case", ["demo"], result, 1.0, "/home/u"
        )


def test_sanitize_stream_keeps_valid_jsonl(capture) -> None:
    raw = (
        '{"type": "text", "text": "see sk-proj-abcdefghijklmnopqrstuvwxyz"}\n'
        "not json: /Users/real-person/file.txt\n"
    )
    out = capture.sanitize_stream(raw, "/Users/real-person")
    lines = out.splitlines()

    assert json.loads(lines[0])["text"] == "see [REDACTED]"
    assert "$HOME/file.txt" in lines[1]
    assert out.endswith("\n")


def test_write_fixtures_never_persists_env_values(capture, tmp_path) -> None:
    secret = "super-secret-value-123"
    result = subprocess.CompletedProcess(
        args=["demo"],
        returncode=1,
        stdout='{"type": "text", "text": "ran super-secret-value-123"}\n',
        stderr=f"error: bad key {secret} under /Users/real-person\n",
    )
    meta = capture.write_fixtures(
        tmp_path,
        profile="demo",
        case="new_turn",
        cmd=["demo", "--key", secret],
        result=result,
        duration_s=0.5,
        home="/Users/real-person",
        extra_env={"DEMO_KEY": secret},
    )

    on_disk = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(tmp_path.rglob("*")) if p.is_file()
    )
    assert secret not in on_disk
    assert "/Users/real-person" not in on_disk
    assert meta["env_keys"] == ["DEMO_KEY"]
    assert "DEMO_KEY=" not in on_disk
    assert not list(tmp_path.rglob("*.tmp"))  # atomic writes leave nothing behind


@pytest.mark.parametrize("bad", ["../escape", "a/b", ".hidden", "with space", ""])
def test_safe_component_rejects_path_traversal(capture, bad) -> None:
    with pytest.raises(ValueError):
        capture._safe_component(bad, "profile")


def test_parse_args_strips_leading_double_dash(capture) -> None:
    args = capture.parse_args(["--profile", "codex", "--case", "new_turn", "--", "codex", "exec"])
    assert args.cmd == ["codex", "exec"]


def test_parse_args_requires_a_command(capture) -> None:
    with pytest.raises(SystemExit):
        capture.parse_args(["--profile", "codex", "--case", "new_turn"])

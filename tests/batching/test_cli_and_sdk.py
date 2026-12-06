"""Phase 4 TDD tests: OneChatClient.submit_batch and `onechat batch` CLI commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from router_fakes import fake_executors_factory
from typer.testing import CliRunner

import onechat.batching.cli as batch_cli
import onechat.cli as cli_module
from onechat.sdk import AsfClient

RUNNER = CliRunner()


def test_sdk_submit_batch_and_cli_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = AsfClient._for_tests(tmp_path, fake_executors_factory(tmp_path))
    monkeypatch.setattr(batch_cli, "AsfClient", lambda **kw: client)
    monkeypatch.setattr(client, "close", lambda: None)

    req_file = tmp_path / "reqs.jsonl"
    req_file.write_text(
        json.dumps(
            {
                "caller_custom_id": "pkt:task-1",
                "system": "sys",
                "messages": [{"role": "user", "content": "analyze"}],
                "max_tokens": 512,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    res = RUNNER.invoke(
        cli_module.app,
        [
            "batch",
            "submit",
            "--provider",
            "openai",
            "--model",
            "gpt-5-mini",
            "--input",
            str(req_file),
        ],
    )
    assert res.exit_code == 0, res.output
    batch_id = json.loads(res.stdout)["batch_ids"][0]

    st = RUNNER.invoke(cli_module.app, ["batch", "status", batch_id])
    assert st.exit_code == 0, st.output
    assert json.loads(st.stdout)["state"] == "draft"

    out_jsonl = RUNNER.invoke(cli_module.app, ["batch", "results", batch_id, "--jsonl"])
    assert out_jsonl.exit_code == 0, out_jsonl.output
    row = json.loads(out_jsonl.stdout.strip())
    assert row["caller_custom_id"] == "pkt:task-1"
    assert row["status"] == "pending"

    gc_res = RUNNER.invoke(cli_module.app, ["batch", "gc", "--older-than", "1"])
    assert gc_res.exit_code == 0, gc_res.output
    assert "removed_files" in json.loads(gc_res.stdout)

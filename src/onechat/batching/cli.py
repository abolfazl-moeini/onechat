"""Typer CLI subcommands for `onechat batch`."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import typer

from ..config import _expand_tilde
from ..sdk import AsfClient
from .adapters.anthropic import AnthropicBatchAdapter
from .adapters.gemini import GeminiDeveloperAdapter
from .adapters.openai import OpenAIBatchAdapter
from .models import VALID_TRANSITIONS, BatchLeaseLost, JobState, Provider
from .poller import BatchDaemon
from .store import BatchStore

batch_app = typer.Typer(help="async native Batch API jobs", no_args_is_help=True)
_CONFIG_OPT = typer.Option(None, "--config")
_PROVIDER_OPT = typer.Option(..., "--provider")
_INPUT_OPT = typer.Option(..., "--input", exists=True, readable=True)
_TERMINAL_JOB_STATES = {
    JobState.PARSED.value,
    JobState.COMPLETED.value,
    JobState.PARTIAL_FAILED.value,
    JobState.EXPIRED.value,
    JobState.FAILED.value,
    JobState.CANCELLED.value,
    JobState.RESUMED.value,
}


def _default_adapters() -> dict[Provider, object]:
    return {
        Provider.OPENAI: OpenAIBatchAdapter(),
        Provider.ANTHROPIC: AnthropicBatchAdapter(),
        Provider.GEMINI: GeminiDeveloperAdapter(),
    }


def _daemon_for(client: AsfClient) -> BatchDaemon:
    art_dir = Path(_expand_tilde(client.config.batching.artifact_dir, Path.home()))
    return BatchDaemon(
        BatchStore(client.store),
        _default_adapters(),  # type: ignore[arg-type]
        art_dir,
        base_poll_s=client.config.batching.base_poll_s,
        max_poll_s=client.config.batching.max_poll_s,
        lease_ttl_s=client.config.batching.lease_ttl_s,
    )


@batch_app.command("submit")
def batch_submit(
    provider: Provider = _PROVIDER_OPT,
    model: str = typer.Option(..., "--model"),
    input_path: Path = _INPUT_OPT,
    endpoint: str = typer.Option("/v1/chat/completions", "--endpoint"),
    retry_budget: int | None = typer.Option(None, "--retry-budget"),
    max_cost_usd: float | None = typer.Option(None, "--max-cost-usd"),
    run_id: str | None = typer.Option(None, "--run-id"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Queue a JSONL batch file into SQLite and print created batch_id(s)."""
    items = [
        json.loads(line)
        for line in input_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    client = AsfClient(config_path=config_path)
    try:
        try:
            ids = client.submit_batch(
                provider,
                model,
                items,
                endpoint=endpoint,
                retry_budget=retry_budget,
                max_cost_usd=max_cost_usd,
                run_id=run_id,
            )
        except ValueError as exc:
            typer.echo(json.dumps({"error": str(exc)}), err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(json.dumps({"batch_ids": ids}))
    finally:
        client.close()


@batch_app.command("status")
def batch_status(
    batch_id: str | None = typer.Argument(None),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Show one batch job or list recent batch jobs."""
    client = AsfClient(config_path=config_path)
    try:
        bs = BatchStore(client.store)
        out = bs.get_job(batch_id) if batch_id else bs.list_jobs()
        typer.echo(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        client.close()


@batch_app.command("results")
def batch_results(
    batch_id: str,
    jsonl: bool = typer.Option(False, "--jsonl"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Print parsed batch item results (JSON or standard onechat JSONL)."""
    client = AsfClient(config_path=config_path)
    try:
        bs = BatchStore(client.store)
        if bs.get_job(batch_id) is None:
            typer.echo(json.dumps({"batch_id": batch_id, "error": "Unknown batch_id"}), err=True)
            raise typer.Exit(code=1)
        rows = bs.load_results(batch_id)
        if jsonl:
            for r in rows:
                typer.echo(
                    json.dumps(
                        {
                            "caller_custom_id": r["caller_custom_id"],
                            "status": r["state"],
                            "output_text": r["output_text"],
                            "finish_reason": r["finish_reason"],
                            "error_code": r["error_code"],
                            "error_message": r["error_message"],
                            "cost_usd": str(r["cost_usd"]),
                        },
                        ensure_ascii=False,
                    )
                )
        else:
            typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))
    finally:
        client.close()


@batch_app.command("watch")
def batch_watch(
    batch_id: str,
    interval_s: float = typer.Option(5.0, "--interval"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Poll until a batch reaches a terminal parsed/failed/cancelled state."""
    client = AsfClient(config_path=config_path)
    terminal = {
        "parsed",
        "completed",
        "partial_failed",
        "expired",
        "failed",
        "cancelled",
        "resumed",
    }
    try:
        daemon = _daemon_for(client)
        while True:
            asyncio.run(daemon.tick())
            job = daemon.store.get_job(batch_id)
            if job is None:
                raise typer.BadParameter(f"Unknown batch_id: {batch_id}")
            if job["state"] in terminal:
                typer.echo(json.dumps(job, ensure_ascii=False))
                break
            time.sleep(interval_s)
    finally:
        client.close()


def _cancel_remote_and_mark(daemon: BatchDaemon, batch_id: str, owner: str, job: dict) -> None:
    """Remote-cancel first, then mark; a lease lost during the call is a clean CLI error."""
    if job.get("remote_batch_id"):
        adapter = daemon.adapters[Provider(job["provider"])]
        asyncio.run(adapter.cancel(str(job["remote_batch_id"])))
    try:
        daemon.store.transition(batch_id, owner, JobState.CANCELLED)
    except (BatchLeaseLost, ValueError) as exc:
        typer.echo(json.dumps({"batch_id": batch_id, "error": str(exc)}), err=True)
        raise typer.Exit(code=1) from exc


@batch_app.command("cancel")
def batch_cancel(batch_id: str, config_path: Path | None = _CONFIG_OPT) -> None:
    """Cancel a pending/running batch job (idempotent once terminal)."""
    client = AsfClient(config_path=config_path)
    try:
        daemon = _daemon_for(client)
        job = daemon.store.get_job(batch_id)
        if job is None:
            raise typer.BadParameter(f"Unknown batch_id: {batch_id}")
        if job["state"] in _TERMINAL_JOB_STATES:
            typer.echo(json.dumps({"batch_id": batch_id, "state": job["state"], "noop": True}))
            return
        owner = daemon._owner
        if not daemon.store.claim_job(batch_id, owner, time.time() + 60.0, time.time()):
            typer.echo(
                json.dumps({"batch_id": batch_id, "error": "lease held by another worker"}),
                err=True,
            )
            raise typer.Exit(code=1)
        try:
            job = daemon.store.get_job(batch_id) or job
            if JobState.CANCELLED not in VALID_TRANSITIONS[JobState(job["state"])]:
                typer.echo(
                    json.dumps(
                        {"batch_id": batch_id, "error": f"cannot cancel from {job['state']}"}
                    ),
                    err=True,
                )
                raise typer.Exit(code=1)
            _cancel_remote_and_mark(daemon, batch_id, owner, job)
        finally:
            daemon.store.release_lease(batch_id, owner)
        typer.echo(json.dumps({"batch_id": batch_id, "state": "cancelled"}))
    finally:
        client.close()


@batch_app.command("reconcile")
def batch_reconcile(
    batch_id: str,
    remote_id: str = typer.Option(..., "--remote-id"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Manually attach a remote batch ID to a SUBMISSION_UNKNOWN job."""
    client = AsfClient(config_path=config_path)
    try:
        bs = BatchStore(client.store)
        owner = "cli-reconcile"
        if not bs.claim_job(batch_id, owner, time.time() + 60.0, time.time()):
            raise typer.Exit(code=1)
        try:
            bs.transition(
                batch_id,
                owner,
                JobState.POLLING,
                remote_batch_id=remote_id,
                poll_attempts=0,
                next_poll_at=0.0,
            )
        finally:
            bs.release_lease(batch_id, owner)
        typer.echo(json.dumps({"batch_id": batch_id, "remote_batch_id": remote_id}))
    finally:
        client.close()


@batch_app.command("daemon")
def batch_daemon_cmd(
    interval_s: float = typer.Option(5.0, "--interval"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Run standalone BatchDaemon polling loop."""
    client = AsfClient(config_path=config_path)
    try:
        daemon = _daemon_for(client)
        stop = asyncio.Event()
        asyncio.run(daemon.run_forever(stop, interval_s=interval_s))
    except KeyboardInterrupt:
        pass
    finally:
        client.close()


@batch_app.command("gc")
def batch_gc(
    older_than_days: int = typer.Option(14, "--older-than"),
    config_path: Path | None = _CONFIG_OPT,
) -> None:
    """Prune raw JSONL batch artifacts older than N days while preserving SQLite rows."""
    client = AsfClient(config_path=config_path)
    try:
        removed = _daemon_for(client).gc_artifacts(older_than_s=older_than_days * 86400.0)
        typer.echo(json.dumps({"removed_files": removed}))
    finally:
        client.close()

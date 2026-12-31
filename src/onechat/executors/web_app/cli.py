"""User-facing commands for the browser bridge."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from .bridge import BridgeClient, default_web_state_dir, is_bridge_alive
from .host import run_native_host
from .installer import (
    export_extension_dir,
    install_native_host,
    installed_hosts,
    uninstall_native_host,
)

web_app_cli = typer.Typer(
    help="browser extension bridge for web_app executors", no_args_is_help=True
)
_DEST_OPT = typer.Option(None, "--dest")
_BROWSER_OPT = typer.Option("chrome", "--browser")
_STATE_DIR_OPT = typer.Option(None, "--state-dir")
_EXTENSION_ID_OPT = typer.Option(..., "--extension-id")


def _resolve_abs_state_dir(state_dir: Path | None) -> Path | None:
    if state_dir is None:
        return None
    expanded = state_dir.expanduser()
    if not expanded.is_absolute():
        raise typer.BadParameter("--state-dir must be an absolute path")
    return expanded


@web_app_cli.command("extension-path")
def extension_path(dest: Path | None = _DEST_OPT) -> None:
    typer.echo(str(export_extension_dir(dest)))


@web_app_cli.command("install-host")
def install_host(
    extension_id: str = _EXTENSION_ID_OPT,
    browser: str = _BROWSER_OPT,
    state_dir: Path | None = _STATE_DIR_OPT,
) -> None:
    typer.echo(
        str(install_native_host(extension_id, browser, state_dir=_resolve_abs_state_dir(state_dir)))
    )


@web_app_cli.command("uninstall-host")
def uninstall_host(
    browser: str = _BROWSER_OPT,
    state_dir: Path | None = _STATE_DIR_OPT,
) -> None:
    typer.echo(
        "removed"
        if uninstall_native_host(browser, state_dir=_resolve_abs_state_dir(state_dir))
        else "not installed"
    )


@web_app_cli.command("status")
def status(state_dir: Path | None = _STATE_DIR_OPT) -> None:
    state = _resolve_abs_state_dir(state_dir) or default_web_state_dir()
    alive = is_bridge_alive(state)
    typer.echo(f"bridge: {'running' if alive else 'stopped'}")
    typer.echo("installed: " + (", ".join(installed_hosts()) or "none"))
    if alive:
        try:
            pong = asyncio.run(BridgeClient(state).ping(timeout_s=3))
        except Exception as exc:  # noqa: BLE001 - diagnostic status command
            typer.echo(f"extension: unreachable ({type(exc).__name__})")
            raise typer.Exit(code=1) from None
        if not isinstance(pong, dict) or pong.get("ok") is not True:
            typer.echo("extension: unreachable (negative pong)")
            raise typer.Exit(code=1)
        version = pong.get("extension_version") or "unknown"
        sites = ", ".join(pong.get("sites") or ()) or "none"
        typer.echo(f"extension: connected (v{version}, sites={sites})")


@web_app_cli.command(
    "host", context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
)
def web_host(
    ctx: typer.Context,
    state_dir: Path | None = _STATE_DIR_OPT,
) -> None:
    """Internal Chrome Native Messaging stdio host entrypoint."""
    asyncio.run(run_native_host(_resolve_abs_state_dir(state_dir)))

"""GeminiDesktopExecutor: drives native Gemini.app (macOS AX) / Gemini.exe (Windows UIA)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from ...contracts import Event, ExecutorSpec, OnEvent, Stop, TurnRequest, TurnResult
from ...model_match import sanitize_served_model, served_model_reason
from ...redact import make_diagnostic_redactor, make_secret_redactor
from ...transport import ErrorKind
from . import win_compat
from .helper import HelperResult, NativeHelperClient, classify_helper_error_kind
from .ipc import (
    TurnIPC,
    build_wrapper_prompt,
    cleanup_turn_ipc,
    create_turn_ipc,
    read_completed_result,
)
from .win_compat import (
    acquire_file_lock,
    default_state_dir,
    ensure_private_dir,
    is_reparse_point_path,
    open_private_lock,
    release_file_lock,
)

_DEFAULT_POLL_INTERVAL_S = 2.0
_STATUS_CHECK_EVERY_S = 8.0
_IDLE_WITHOUT_RESULT_GRACE_S = 20.0
_IDLE_BEFORE_FOLLOWUP_WAIT_S = 60.0


def _emit(on_event: OnEvent | None, kind: str, text: str, redact: Any) -> None:
    if on_event is None:
        return
    with contextlib.suppress(Exception):
        on_event(Event(kind=kind, text=redact(text)))


def _extract_model_name(raw_ui_name: object) -> str | None:
    """Normalize 'Neon, Choose model' -> 'Neon' before sanitizing."""
    if not isinstance(raw_ui_name, str):
        return None
    text = raw_ui_name.strip()
    if not text:
        return None
    text = text.removeprefix("Open mode picker, currently ").strip()
    first = re.split(r"[,，]", text, maxsplit=1)[0].strip()
    if first.lower() in {"choose model", "open mode picker", "select model"}:
        return None
    return sanitize_served_model(first)


class _DesktopError(Exception):
    def __init__(
        self,
        message: str,
        kind: ErrorKind = "runner_local",
        *,
        transport_hint: str | None = None,
        stopped_confirmed: bool = False,
    ):
        super().__init__(message)
        self.kind = kind
        self.transport_hint = transport_hint
        self.stopped_confirmed = stopped_confirmed


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if resolved paths a and b are equal or one is an ancestor of the other."""
    pa = Path(os.path.normcase(str(a.resolve())))
    pb = Path(os.path.normcase(str(b.resolve())))
    return pa.is_relative_to(pb) or pb.is_relative_to(pa)


def _check_account(res: HelperResult, alias: str) -> None:
    if (
        res.code == 20
        or res.data.get("account_verified") is False
        or res.data.get("active_user_alias", alias) != alias
    ):
        raise _DesktopError("Gemini Desktop account changed or is ambiguous")


def _diagnostic(res: HelperResult, fallback: str) -> str:
    # UI labels, aliases and paths may contain secrets or the router's stale-session phrases.
    reasons = {
        10: "Accessibility permission or Windows elevation mismatch",
        11: "Gemini Desktop app or window unavailable",
        12: "Desktop action blocked. Check the sidebar and composer",
        13: "Connected folder unavailable or ambiguous",
        16: "Submission could not be confirmed",
        17: "Manual approval required",
        18: "Conversation busy or unavailable",
        20: "Active account unavailable or ambiguous",
        124: "Desktop helper timed out",
    }
    return reasons.get(res.code, fallback)


def _check_result(res: HelperResult, fallback: str) -> None:
    if not res.ok:
        raise _DesktopError(
            _diagnostic(res, fallback), classify_helper_error_kind(res.code, res.error)
        )


class GeminiDesktopExecutor:
    """Cross-platform native Gemini Desktop Task Mode executor."""

    def __init__(
        self,
        spec: ExecutorSpec,
        *,
        state_dir: Path | None = None,
        helper: NativeHelperClient | None = None,
        poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        self.spec = spec
        self._state_dir = (
            Path(spec.desktop_state_dir).expanduser()
            if spec.desktop_state_dir
            else (state_dir or default_state_dir())
        )
        # Keep compiled helper executables in an OS-private cache independent of
        # configurable desktop_state_dir so a misconfigured state dir cannot execute binaries.
        self._cache_dir = (
            state_dir if state_dir is not None else win_compat.default_helper_cache_dir()
        )
        self._helper = helper or NativeHelperClient(self._cache_dir)
        self._poll_interval_s = max(0.05, poll_interval_s)
        self._redactor = make_secret_redactor(list(spec.env), spec.env.values())
        self._diag_redactor = make_diagnostic_redactor(list(spec.env), spec.env.values())

    def available(self) -> bool:
        return self._helper.available()

    async def diagnose(self) -> dict[str, Any]:
        """Run a live read-only native helper check for programmatic diagnostics."""
        if not self._helper.available():
            return {
                "ok": False,
                "available": False,
                "error": "unsupported platform, app, or compiler missing",
            }
        try:
            res = await self._helper.call(["check"], timeout_s=15.0)
        except Exception:
            return {"ok": False, "available": True, "error": "Desktop check failed"}
        keys = (
            "gemini_running",
            "gemini_installed",
            "trusted",
            "sidebar_visible",
            "main_window_available",
        )
        return {
            "ok": res.ok,
            "available": True,
            **{k: res.data[k] for k in keys if isinstance(res.data.get(k), bool)},
            "error": "" if res.ok else _diagnostic(res, "Desktop check failed"),
        }

    def _model(self, raw: object) -> str | None:
        name = _extract_model_name(raw)
        return name if name and self._diag_redactor(name) == name else None

    async def run(self, req: TurnRequest, on_event: OnEvent | None = None) -> TurnResult:
        started = time.monotonic()
        try:
            workdir = req.workdir.expanduser().resolve(strict=True)
        except OSError:
            return self._fail(
                Stop.ERROR,
                "Gemini Desktop working directory is unavailable",
                started,
                error_kind="runner_local",
                had_model_call=False,
            )
        if _paths_overlap(self._state_dir, workdir) or _paths_overlap(self._cache_dir, workdir):
            return self._fail(
                Stop.ERROR,
                "Desktop state directory must be outside the connected folder",
                started,
                error_kind="runner_local",
                had_model_call=False,
            )
        # All sessions drive one foreground composer. Never race another UI operation.
        with contextlib.ExitStack() as stack:
            try:
                ensure_private_dir(self._state_dir, 0o700)
                lock = self._state_dir / ".desktop.lock"
                fh = stack.enter_context(open_private_lock(lock))
                acquire_file_lock(fh, non_blocking=True)
                stack.callback(release_file_lock, fh)
            except (OSError, ValueError):
                return self._fail(
                    Stop.ERROR,
                    "Gemini Desktop is busy or its lock is unavailable",
                    started,
                    error_kind="runner_local",
                    had_model_call=False,
                )
            return await self._run_locked(req, workdir, on_event, started)

    async def _run_locked(
        self, req: TurnRequest, workdir: Path, on_event: OnEvent | None, started: float
    ) -> TurnResult:
        ipc = None
        conv_id = None
        account_alias = ""
        served_model = None
        dispatched: bool | None = False
        transport_hint: str | None = None
        active_read: list[asyncio.Task[str | None]] = []
        try:
            async with asyncio.timeout(req.timeout_s):
                _emit(on_event, "status", "Checking Gemini Desktop state...", self._diag_redactor)
                chk = await self._helper.call(["check"], timeout_s=20)
                _check_result(chk, "Gemini Desktop check failed")
                if chk.data.get("gemini_running") is not True:
                    raise _DesktopError("Gemini Desktop app is not running", "structural_local")
                account_alias = chk.data.get("active_user_alias")
                if not isinstance(account_alias, str) or not account_alias.strip():
                    raise _DesktopError("Gemini Desktop account unavailable")
                mount = await self._helper.call(
                    ["resolve-mount", "--dir", str(workdir)], timeout_s=20
                )
                _check_account(mount, account_alias)
                _check_result(mount, "Directory not authorized in Gemini Desktop")
                mount_dir = Path(mount.data["mount_dir"])
                if not mount_dir.is_absolute() or is_reparse_point_path(mount_dir):
                    raise _DesktopError("Invalid Gemini Desktop mount")
                mount_resolved = mount_dir.resolve(strict=True)
                if not workdir.is_relative_to(mount_resolved):
                    raise _DesktopError("Invalid Gemini Desktop mount")
                if _paths_overlap(self._state_dir, mount_resolved) or _paths_overlap(
                    self._cache_dir, mount_resolved
                ):
                    raise _DesktopError(
                        "Desktop state directory must be outside the connected folder"
                    )
                conv_id, slot_unknown = await self._acquire_slot(
                    req.native_session_id, mount_dir, workdir, account_alias, on_event
                )
                if slot_unknown is not None:
                    dispatched = None
                    stop_cid = slot_unknown[1]
                    if stop_cid:
                        conv_id = stop_cid
                        if not await self._best_effort_stop(stop_cid, account_alias):
                            transport_hint = "unconfirmed_stop"
                    else:
                        transport_hint = "unconfirmed_stop"
                    raise _DesktopError(slot_unknown[0], transport_hint=transport_hint)
                turn_id = "oc_" + secrets.token_hex(16)
                claim_lock = threading.Lock()
                abandoned = False
                created_holder: list[TurnIPC] = []

                def _create_ipc_safe() -> TurnIPC | None:
                    created = create_turn_ipc(mount_dir, workdir, turn_id, req.prompt)
                    with claim_lock:
                        if abandoned:
                            cleanup_turn_ipc(created)
                            return None
                        created_holder.append(created)
                        return created

                creation = asyncio.create_task(asyncio.to_thread(_create_ipc_safe))
                creation.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                try:
                    ipc = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    with claim_lock:
                        abandoned = True
                        if created_holder:
                            ipc = created_holder[0]
                    raise
                if ipc is None:
                    raise _DesktopError("IPC creation aborted")
                _emit(
                    on_event, "status", "Dispatching turn to Gemini Desktop...", self._diag_redactor
                )
                dispatched = None
                sent = await self._helper.call(
                    [
                        "send",
                        "--conv-id",
                        conv_id,
                        "--mount-dir",
                        str(mount_dir),
                        "--prompt",
                        build_wrapper_prompt(ipc),
                        "--expected-account",
                        account_alias,
                    ],
                    timeout_s=45,
                )
                _check_account(sent, account_alias)
                if sent.data.get("conv_id", conv_id) != conv_id:
                    raise _DesktopError(
                        "Unverified Gemini Desktop send target",
                        transport_hint="unconfirmed_stop",
                    )
                if not sent.ok:
                    if sent.data.get("submission_state") == "pre_send_failed":
                        dispatched = False
                        if sent.code == 19:
                            raise _DesktopError("No conversation found in Gemini Desktop")
                    else:
                        stopped = await self._best_effort_stop(conv_id, account_alias)
                        if not stopped:
                            transport_hint = "unconfirmed_stop"
                        raise _DesktopError(
                            _diagnostic(sent, "Gemini Desktop send failed"),
                            classify_helper_error_kind(sent.code, sent.error),
                            transport_hint=transport_hint,
                            stopped_confirmed=stopped,
                        )
                    _check_result(sent, "Gemini Desktop send failed")
                dispatched = True
                served_model = self._model(sent.data.get("ui_model_name")) or self._model(
                    chk.data.get("ui_model_name")
                )
                text, served_model = await self._poll_for_result(
                    ipc, conv_id, account_alias, served_model, on_event, active_read
                )
                return TurnResult(
                    stop=Stop.DONE,
                    text=self._redactor(text),
                    native_session_id=conv_id,
                    duration_s=max(0.0, time.monotonic() - started),
                    served_model=served_model,
                    served_model_reason=served_model_reason(served_model, had_model_call=True),
                )
        except (TimeoutError, asyncio.CancelledError) as exc:
            if dispatched is not False and not await self._best_effort_stop(conv_id, account_alias):
                transport_hint = "unconfirmed_stop"
            if isinstance(exc, asyncio.CancelledError):
                raise
            return self._fail(
                Stop.TIMEOUT,
                f"Gemini Desktop turn timed out after {req.timeout_s}s",
                started,
                conv_id=conv_id,
                served_model=served_model,
                had_model_call=dispatched,
                error_kind="timeout_wall" if dispatched else "runner_local",
                transport_hint=transport_hint,
            )
        except _DesktopError as exc:
            hint = exc.transport_hint or transport_hint
            if dispatched is not False and not exc.stopped_confirmed and hint is None:
                hint = "unconfirmed_stop"
            return self._fail(
                Stop.ERROR,
                str(exc),
                started,
                error_kind=exc.kind,
                conv_id=conv_id,
                served_model=served_model,
                had_model_call=dispatched,
                transport_hint=hint,
            )
        except Exception as exc:
            if dispatched is not False and not await self._best_effort_stop(conv_id, account_alias):
                transport_hint = "unconfirmed_stop"
            return self._fail(
                Stop.ERROR,
                f"Gemini Desktop operation failed ({type(exc).__name__})",
                started,
                error_kind="runner_local",
                conv_id=conv_id,
                served_model=served_model,
                had_model_call=dispatched,
                transport_hint=transport_hint,
            )
        finally:
            # Join any active result-file reader thread before unlinking (Windows handle safety).
            if active_read:
                read_task = active_read[-1]
                while not read_task.done():
                    try:
                        await asyncio.shield(read_task)
                    except (asyncio.CancelledError, Exception):
                        if read_task.done():
                            break
                with contextlib.suppress(Exception):
                    read_task.result()
            if ipc is not None:
                cleanup_turn_ipc(ipc)

    def _validate_id(self, cid: object) -> str:
        if (
            not isinstance(cid, str)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,255}", cid)
            or self._diag_redactor(cid) != cid
        ):
            raise _DesktopError("Invalid Gemini Desktop conversation ID")
        return cid

    async def _acquire_slot(
        self, existing: str | None, mount: Path, workdir: Path, alias: str, on_event: OnEvent | None
    ) -> tuple[str, tuple[str, str | None] | None]:
        if existing:
            cid = self._validate_id(existing)
            await self._wait_until_idle(cid, alias, on_event)
            return cid, None
        _emit(on_event, "status", "Preparing Gemini Desktop slot...", self._diag_redactor)
        res = await self._helper.call(
            [
                "prepare-slot",
                "--policy",
                "explicit-setup",
                "--mount-dir",
                str(mount),
                "--project-dir",
                str(workdir),
                "--name",
                f"[OC] {workdir.name or 'project'}"[:60],
                "--expected-account",
                alias,
            ],
            timeout_s=100,
        )
        _check_account(res, alias)
        if not res.ok:
            pre_send_codes = (2, 10, 11, 12, 13, 20)
            is_pre_send = res.data.get("submission_state") == "pre_send_failed" or (
                res.code in pre_send_codes
                and res.data.get("submission_state") not in ("submission_unknown", "pending_send")
            )
            if not is_pre_send:
                raw_cid = res.data.get("conv_id")
                stop_cid: str | None = None
                with contextlib.suppress(_DesktopError):
                    if raw_cid is not None:
                        stop_cid = self._validate_id(raw_cid)
                return "", (_diagnostic(res, "Gemini Desktop slot preparation failed"), stop_cid)
            _check_result(res, "Gemini Desktop slot preparation failed")
        if res.data.get("conv_found") is False:
            raise _DesktopError("New Gemini Desktop slot unavailable")
        return self._validate_id(res.data.get("conv_id")), None

    async def _status(self, cid: str, alias: str, *, before_send: bool) -> dict[str, Any]:
        args = ["conv-status", "--conv-id", cid, "--expected-account", alias]
        if before_send:
            args.append("--verify-idle")
        for attempt in range(3):
            st = await self._helper.call(args, timeout_s=15)
            _check_account(st, alias)
            if st.ok or st.code not in (1, 124) or attempt == 2:
                break
            await asyncio.sleep(self._poll_interval_s)
        if st.data.get("conv_id", cid) != cid:
            raise _DesktopError("Unverified Gemini Desktop conversation")
        if st.code == 19 or (st.ok and st.data.get("conv_found") is False):
            # Router rebuilds the bounded handoff only for a stale pre-send session.
            raise _DesktopError(
                "No conversation found in Gemini Desktop"
                if before_send
                else "Gemini Desktop conversation disappeared after send"
            )
        if not st.ok and not before_send:
            stopped = await self._best_effort_stop(cid, alias)
            raise _DesktopError(
                _diagnostic(st, "Gemini Desktop status unavailable"),
                classify_helper_error_kind(st.code, st.error),
                transport_hint=None if stopped else "unconfirmed_stop",
                stopped_confirmed=stopped,
            )
        _check_result(st, "Gemini Desktop status unavailable")
        if st.data.get("conv_found") is not True:
            raise _DesktopError("Unverified Gemini Desktop conversation")
        return st.data

    async def _wait_until_idle(self, cid: str, alias: str, on_event: OnEvent | None) -> None:
        try:
            async with asyncio.timeout(_IDLE_BEFORE_FOLLOWUP_WAIT_S):
                while True:
                    data = await self._status(cid, alias, before_send=True)
                    if data.get("failed_badge") or data.get("badge") == "failed":
                        # Matches stale_session() so Router invalidates and opens a fresh slot.
                        raise _DesktopError(
                            "Failed to resume conversation in Gemini Desktop (failed state)"
                        )
                    if not (
                        data.get("in_progress")
                        or data.get("has_stop_button")
                        or data.get("pending_send")
                        or data.get("waiting_tool_name")
                        or data.get("needs_attention")
                        or data.get("conv_selected") is False
                        or data.get("badge") == "unknown"
                        or data.get("stop_button_state") in ("uncertain", "unprobed")
                    ):
                        return
                    _emit(
                        on_event,
                        "status",
                        "Waiting for previous Gemini Desktop turn to settle...",
                        self._diag_redactor,
                    )
                    await asyncio.sleep(self._poll_interval_s)
        except TimeoutError as exc:
            raise _DesktopError("Previous Gemini Desktop turn is still busy") from exc

    async def _read_result_tracked(
        self, ipc: TurnIPC, active_read: list[asyncio.Task[str | None]]
    ) -> str | None:
        task = asyncio.create_task(asyncio.to_thread(read_completed_result, ipc))
        active_read.clear()
        active_read.append(task)
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                active_read.clear()

    async def _poll_for_result(
        self,
        ipc: TurnIPC,
        cid: str,
        alias: str,
        served_model: str | None,
        on_event: OnEvent | None,
        active_read: list[asyncio.Task[str | None]],
    ) -> tuple[str, str | None]:
        next_status = 0.0
        idle_since = None
        tried_backup = False
        while True:
            result = await self._read_result_tracked(ipc, active_read)
            if result is not None or time.monotonic() >= next_status:
                data = await self._status(cid, alias, before_send=False)
                now = time.monotonic()
                next_status = now + _STATUS_CHECK_EVERY_S
                served_model = served_model or self._model(data.get("ui_model_name"))
                # A file can land while the UI status probe is in flight.
                result = await self._read_result_tracked(ipc, active_read)
                if result is not None:
                    return result, served_model
                if data.get("failed_badge"):
                    raise _DesktopError("Gemini Desktop reported a failed turn")
                if data.get("needs_attention") or data.get("waiting_tool_name"):
                    idle_since = None
                    if (
                        not tried_backup
                        and not data.get("waiting_tool_name")
                        and (data.get("conv_selected") is not False)
                    ):
                        tried_backup = True
                        dm = await self._helper.call(
                            [
                                "dismiss-backup-prompt",
                                "--conv-id",
                                cid,
                                "--expected-account",
                                alias,
                            ],
                            timeout_s=15,
                        )
                        _check_account(dm, alias)
                        if dm.ok and dm.data.get("backup_skipped"):
                            _emit(
                                on_event,
                                "status",
                                "Dismissed Gemini backup-limit prompt.",
                                self._diag_redactor,
                            )
                            await asyncio.sleep(self._poll_interval_s)
                            continue
                    _emit(
                        on_event,
                        "status",
                        "Gemini Desktop is waiting for manual confirmation",
                        self._diag_redactor,
                    )
                elif (
                    data.get("in_progress")
                    or data.get("has_stop_button")
                    or data.get("pending_send")
                    or data.get("conv_selected") is False
                    or data.get("stop_button_state") in ("uncertain", "unprobed")
                ):
                    tried_backup = False
                    idle_since = None
                    _emit(on_event, "status", "Gemini Desktop is working...", self._diag_redactor)
                else:
                    tried_backup = False
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since >= _IDLE_WITHOUT_RESULT_GRACE_S:
                        stopped = await self._best_effort_stop(cid, alias)
                        raise _DesktopError(
                            "Gemini Desktop stopped without writing a completed result.md sentinel",
                            transport_hint=None if stopped else "unconfirmed_stop",
                            stopped_confirmed=stopped,
                        )
            await asyncio.sleep(self._poll_interval_s)

    async def _best_effort_stop(self, conv_id: str | None, account_alias: str) -> bool:
        if not conv_id:
            return False
        args = ["stop", "--conv-id", conv_id, "--wait-sec", "10"]
        if account_alias:
            args.extend(["--expected-account", account_alias])
        with contextlib.suppress(Exception):
            res = await self._helper.call(args, timeout_s=15.0)
            return res.ok and res.data.get("stopped") is True
        return False

    def _fail(
        self,
        stop: Stop,
        message: str,
        started: float,
        *,
        error_kind: ErrorKind | None = None,
        conv_id: str | None = None,
        served_model: str | None = None,
        had_model_call: bool | None = None,
        transport_hint: str | None = None,
    ) -> TurnResult:
        return TurnResult(
            stop=stop,
            error=self._diag_redactor(message),
            error_kind=error_kind,
            transport_hint=transport_hint,
            native_session_id=conv_id,
            duration_s=max(0.0, time.monotonic() - started),
            served_model=served_model,
            served_model_reason=served_model_reason(served_model, had_model_call=had_model_call),
        )

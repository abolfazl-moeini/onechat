"""Chat-only executor for supported browser AI applications."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ...contracts import Event, ExecutorSpec, OnEvent, Stop, TurnRequest, TurnResult, Usage
from ...executors._private_fs import paths_overlap
from ...model_match import sanitize_served_model, served_model_reason
from ...quota import parse_retry_after
from ...redact import make_diagnostic_redactor, make_secret_redactor, redact_tree
from .bridge import BridgeClient, default_web_state_dir, is_bridge_alive, site_lock
from .protocol import MAX_WEB_PROMPT_CHARS, RunTurnMessage, validate_conversation_id


class WebAppExecutor:
    def __init__(self, spec: ExecutorSpec, *, client_factory=None) -> None:
        self.spec = spec
        self._state_dir = (
            Path(spec.web_state_dir).expanduser() if spec.web_state_dir else default_web_state_dir()
        )
        self._client_factory = client_factory or BridgeClient
        secret_values = list(spec.env.values())
        self._redact = make_secret_redactor([], extra_values=secret_values)
        self._diag_redact = make_diagnostic_redactor([], extra_values=secret_values)

    def available(self) -> bool:
        return is_bridge_alive(self._state_dir)

    async def diagnose(self) -> dict[str, Any]:
        from .installer import installed_hosts

        bridge_up = self.available()
        result: dict[str, Any] = {"installed_hosts": installed_hosts(), "bridge": bridge_up}
        if bridge_up:
            client = self._client_factory(self._state_dir)
            try:
                result["ping"] = redact_tree(await client.ping(), self._diag_redact)
                result["site"] = redact_tree(
                    await client.site_status(self.spec.profile), self._diag_redact
                )
            except Exception as exc:
                result["error"] = self._diag_redact(str(exc))
        return result

    async def _best_effort_cancel(
        self, client: Any, msg_id: str, *, suppress_cancel: bool = False
    ) -> None:
        task = asyncio.create_task(client.cancel_turn(msg_id, self.spec.profile))
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        if suppress_cancel:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(task), timeout=2)
        else:
            with contextlib.suppress(Exception, TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=2)

    async def run(self, req: TurnRequest, on_event: OnEvent | None = None) -> TurnResult:
        started = time.monotonic()

        def result(stop: Stop, **kwargs: Any) -> TurnResult:
            return TurnResult(stop=stop, duration_s=max(0.0, time.monotonic() - started), **kwargs)

        if paths_overlap(self._state_dir, req.workdir):
            return result(
                Stop.ERROR,
                error=(
                    "Web bridge state overlaps workdir; set web_state_dir / "
                    "ONECHAT_WEB_BRIDGE_STATE outside workdir or run from a project subdirectory"
                ),
                error_kind="structural_local",
            )
        if not req.prompt.strip():
            return result(Stop.ERROR, error="Prompt is blank", error_kind="other")
        if len(req.prompt) > MAX_WEB_PROMPT_CHARS:
            return result(
                Stop.ERROR, error="Prompt exceeds web app limit", error_kind="context_overflow"
            )
        if not self.available():
            return result(
                Stop.ERROR, error="Web bridge is unavailable", error_kind="structural_local"
            )
        try:
            validated_req_cid = validate_conversation_id(self.spec.profile, req.native_session_id)
        except ValueError:
            return result(
                Stop.ERROR,
                error="Failed to resume conversation: invalid session for web app profile",
                error_kind="other",
            )
        client = self._client_factory(self._state_dir)
        msg_id = uuid4().hex
        try:
            with site_lock(self._state_dir, self.spec.profile, non_blocking=True):
                msg = RunTurnMessage(
                    id=msg_id,
                    site=self.spec.profile,
                    mode=self.spec.web_mode or "default",
                    prompt=req.prompt,
                    conversation_id=validated_req_cid,
                    timeout_s=min(req.timeout_s, 1800),
                )

                def progress(frame: dict[str, Any]) -> None:
                    if on_event:
                        with contextlib.suppress(Exception):
                            on_event(
                                Event(
                                    kind="status",
                                    text=self._diag_redact(str(frame.get("message", "working"))),
                                )
                            )

                try:
                    frame = await client.run_turn(
                        msg, on_progress=progress, timeout_s=min(req.timeout_s, 1800) + 5
                    )
                except TimeoutError:
                    await self._best_effort_cancel(client, msg_id, suppress_cancel=False)
                    return result(
                        Stop.TIMEOUT, error="Web app request timed out", error_kind="timeout_wall"
                    )
                except asyncio.CancelledError:
                    await self._best_effort_cancel(client, msg_id, suppress_cancel=True)
                    raise
        except BlockingIOError:
            return result(Stop.ERROR, error="Web app site is busy", error_kind="pre_send_transient")
        except (OSError, EOFError, ValueError) as exc:
            return result(
                Stop.ERROR, error=self._diag_redact(str(exc)), error_kind="structural_local"
            )

        status = frame.status
        text = self._redact(frame.text)
        error = self._diag_redact(frame.error or "") or None
        conversation_id = None
        if frame.conversation_id is not None:
            try:
                conversation_id = validate_conversation_id(self.spec.profile, frame.conversation_id)
            except ValueError:
                return result(
                    Stop.ERROR,
                    error="Invalid conversation ID from web app",
                    error_kind="structural_local",
                )
            if conversation_id and (
                self._redact(conversation_id) != conversation_id
                or self._diag_redact(conversation_id) != conversation_id
            ):
                return result(
                    Stop.ERROR,
                    error="Refused sensitive conversation ID from web app",
                    error_kind="structural_local",
                )
        if status == "ok":
            if not text.strip():
                return result(Stop.ERROR, error="Empty response from web app", error_kind="other")
            model = sanitize_served_model(frame.observed_model)
            if model and self._diag_redact(model) != model:
                model = None
            truncated = bool(getattr(frame, "truncated", False))
            if truncated and on_event:
                with contextlib.suppress(Exception):
                    on_event(Event(kind="status", text="Response truncated at web bridge limit"))
            return result(
                Stop.DONE,
                text=text,
                native_session_id=conversation_id,
                served_model=model,
                served_model_reason=served_model_reason(model, had_model_call=True),
                transport_hint="truncated" if truncated else None,
                truncated=truncated,
                usage=Usage(cost_status="unknown"),
            )
        if status == "auth_required":
            return result(
                Stop.AUTH,
                error=error or "Sign in to the web app in Chrome",
                usage=Usage(cost_status="unknown"),
            )
        if status == "quota_exceeded":
            retry = (
                frame.retry_after_s
                if frame.retry_after_s is not None
                else parse_retry_after(frame.error or "", datetime.now(UTC))
            )
            return result(
                Stop.QUOTA,
                error=error or "Web app quota exceeded",
                retry_after_s=retry,
                error_kind="session_quota",
                usage=Usage(cost_status="unknown"),
            )
        if status == "stale_conversation":
            return result(
                Stop.ERROR,
                error="Failed to resume conversation: thread not found",
                usage=Usage(cost_status="unknown"),
            )
        if status == "prompt_too_large":
            return result(
                Stop.ERROR,
                error=error or "Prompt exceeds web app limit",
                error_kind="context_overflow",
            )
        if status == "site_unavailable":
            return result(
                Stop.ERROR, error=error or "Web app site unavailable", error_kind="structural_local"
            )
        if status == "timeout":
            await self._best_effort_cancel(client, msg_id, suppress_cancel=False)
            return result(
                Stop.TIMEOUT, error=error or "Web app request timed out", error_kind="timeout_wall"
            )
        if status == "cancelled":
            return result(
                Stop.ERROR,
                error=error or "Web app request cancelled",
                error_kind="pre_send_transient",
            )
        return result(Stop.ERROR, error=error or "Web app request failed", error_kind="other")

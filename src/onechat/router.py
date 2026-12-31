"""Router: one turn across many backends with invisible failover."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import RouterConfig
from .contracts import (
    Capability,
    CostClass,
    Event,
    Executor,
    NoExecutorAvailable,
    OnEvent,
    Reply,
    SessionBusy,
    Stop,
    Tier,
    TurnRequest,
    TurnResult,
)
from .handoff import maybe_compact
from .quota import QuotaBook
from .router_helpers import (
    advance_native,
    apply_executor_overrides,
    build_request,
    git_state_of,
    make_summarizer,
    select_candidates,
    stale_session,
)
from .scoring import skill_allowed
from .selector import Need, clamp_tier, coerce_tier, resolve_tier
from .store import LeaseLost, Store

LEASE_TTL_S = 300.0


class Router:
    """Owns tier selection, failover, session context and turn recording."""

    def __init__(
        self,
        config: RouterConfig,
        store: Store,
        executors: dict[str, Executor],
        quota: QuotaBook,
        git: Callable[[Path], Any] = lambda _p: "",
        max_attempts: int = 4,
        clock: Callable[[], float] = time.time,
        lease_renew_s: float = 60.0,
    ) -> None:
        self.config, self.store, self.executors = config, store, executors
        self.quota, self._git, self.max_attempts = quota, git, max_attempts
        self._clock, self.lease_renew_s = clock, lease_renew_s
        if not 0 < lease_renew_s < LEASE_TTL_S:
            raise ValueError("lease_renew_s must be > 0 and < LEASE_TTL_S")
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_waiters: dict[str, int] = {}

    async def turn(
        self,
        session_id: str,
        prompt: str,
        need: Need,
        on_event: OnEvent | None = None,
        run_id: str | None = None,
    ) -> Reply:
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        self._session_waiters[session_id] = self._session_waiters.get(session_id, 0) + 1
        try:
            async with lock:
                if self.store.get_session(session_id) is None:
                    raise ValueError(f"unknown session {session_id!r}")
                return await self._turn_locked(session_id, prompt, need, on_event, run_id)
        except LeaseLost as exc:
            raise SessionBusy(str(exc)) from exc
        finally:
            remaining = self._session_waiters.get(session_id, 1) - 1
            if remaining <= 0:
                self._session_waiters.pop(session_id, None)
                if not lock.locked() and self._session_locks.get(session_id) is lock:
                    self._session_locks.pop(session_id, None)
            else:
                self._session_waiters[session_id] = remaining

    async def _turn_locked(
        self, session_id: str, prompt: str, need: Need, on_event: OnEvent | None, run_id: str | None
    ) -> Reply:
        session = self.store.get_session(session_id) or {}
        owner = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._acquire_lease(session_id, session, owner)
        lost = asyncio.Event()
        renewal = asyncio.create_task(self._renew_lease(session_id, owner, lost))
        try:
            return await self._turn_leased(session_id, prompt, need, on_event, run_id, owner, lost)
        finally:
            renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await renewal
            self.store.release_lease(session_id, owner)

    def _acquire_lease(self, session_id: str, session: dict[str, Any], owner: str) -> None:
        now, until = self._clock(), session.get("lock_until")
        if session.get("lock_owner") and until and float(until) > now:
            raise SessionBusy(f"session {session_id} busy until {until}")
        if not self.store.acquire_lease(session_id, owner, now + LEASE_TTL_S, now):
            raise SessionBusy(f"session {session_id} busy")

    async def _renew_lease(self, session_id: str, owner: str, lost: asyncio.Event) -> None:
        """Keep the cross-process lease alive while a long turn runs (T12a: CAS + safe)."""
        while True:
            await asyncio.sleep(self.lease_renew_s)
            try:
                now = self._clock()
                still_owned = self.store.renew_lease(
                    session_id, owner, now + LEASE_TTL_S, now_ts=now
                )
            except Exception:
                still_owned = False
            if not still_owned:
                lost.set()
                return

    def _prepare_cands(
        self, session_id: str, prompt: str, need: Need, tier: Tier
    ) -> tuple[list[Any], list[Any], list[Any], Need]:
        bench = getattr(self.config, "benchmark", None)
        ttl = max(2 * getattr(bench, "interval_s", 1800.0), 3600.0) if bench else 3600.0
        p_roles = getattr(bench, "promote_roles", []) if bench else []
        en = getattr(bench, "enabled", True) if bench else False
        specs, roles = apply_executor_overrides(
            [e.spec for e in self.executors.values()],
            self.config.roles,
            self.store.get_executor_overrides(),
            p_roles,
            en,
            self._clock(),
            ttl,
            self._usable,
        )
        if need.allow_fallback:
            roles = self._eligible_roles(roles, need, tier, specs)
        sess = self.store.get_session(session_id) or {}
        wd = Path(str(sess["workdir"])) if sess.get("workdir") else None
        cands, eligible, _, eff_need = select_candidates(
            need, prompt, tier, specs, roles, self.config, self._usable, workdir=wd
        )
        return cands, eligible, specs, eff_need

    def _eligible_roles(
        self, roles: dict[str, str], need: Need, tier: Tier, specs: list[Any]
    ) -> dict[str, str]:
        """Drop role targets that the effective need cannot actually use."""
        by_id = {s.id: s for s in specs}
        out = dict(roles)
        for role, target in roles.items():
            spec = by_id.get(target)
            if spec is None:
                continue
            if (
                not spec.enabled
                or need.capability not in spec.capabilities
                or (need.avoid_family is not None and spec.family == need.avoid_family)
                or (tier is not None and need.executor_id is None and spec.tier < tier)
                or (spec.cost == CostClass.PAID and not self.config.tier_policy.allow_paid)
            ):
                out.pop(role, None)
        return out

    async def _turn_leased(
        self,
        session_id: str,
        prompt: str,
        need: Need,
        on_event: OnEvent | None,
        run_id: str | None,
        owner: str,
        lost: asyncio.Event,
    ) -> Reply:
        tier = self._resolve_tier(need, prompt)
        cands, eligible, specs, eff_need = self._prepare_cands(session_id, prompt, need, tier)
        if not cands:
            raise NoExecutorAvailable(retry_at=self.quota.earliest_available(eligible))
        assistant_idx = self._append_user(
            session_id, prompt, owner, capability=eff_need.capability.value
        )
        failed: list[str] = []
        attempts = cands[: self.max_attempts]
        for idx, spec in enumerate(attempts, 1):
            if lost.is_set():
                raise SessionBusy(f"session {session_id} lease lost")
            if not self.quota.available(spec):
                continue
            self._emit(
                on_event,
                Event(
                    kind="status",
                    text=f"attempt {idx}/{len(attempts)}: {spec.id} ({spec.model})",
                ),
            )
            reservation = self.quota.reserve(spec, session_id, run_id)
            if reservation is None:
                continue
            started_at = self._clock()
            try:
                result, resumed = await self._attempt_with_lease_guard(
                    session_id, spec, eff_need, prompt, failed, on_event, owner, run_id, lost
                )
            except BaseException:
                self.quota.release(reservation)
                raise

            result = self._account_session_cost(session_id, spec.id, result, resumed)
            sole = self._sole_usable(spec, eff_need, tier, specs=specs)
            self.quota.record(
                spec,
                result,
                session_id,
                run_id,
                sole_usable=sole,
                all_specs=specs,
                profiles=self.config.profiles,
                usage_id=reservation,
                started_at=started_at,
            )
            if lost.is_set():
                raise SessionBusy(f"session {session_id} lease lost")
            if result.stop == Stop.DONE:
                return await self._finish(
                    session_id,
                    spec,
                    result,
                    failed,
                    assistant_idx,
                    resumed,
                    on_event,
                    eff_need,
                    owner,
                    run_id,
                )
            failed.append(spec.id)
            if (
                spec.kind == "gemini_desktop"
                and eff_need.capability == Capability.CODE
                and result.transport_hint == "unconfirmed_stop"
            ):
                self._emit(
                    on_event,
                    Event(
                        kind="status",
                        text=f"{spec.id}: stop unconfirmed; refusing concurrent code fallback",
                    ),
                )
                break
            self._emit(on_event, Event(kind="status", text=f"{spec.id}: {result.stop} → next"))
        raise NoExecutorAvailable(retry_at=self.quota.earliest_available(eligible))

    def _resolve_tier(self, need: Need, prompt: str) -> Tier:
        policy = self.config.tier_policy
        exp = coerce_tier(need.tier)
        if exp is not None:
            return clamp_tier(exp, prompt, policy)
        return resolve_tier(need, prompt, policy)

    def _append_user(
        self, session_id: str, prompt: str, owner: str, capability: str | None = None
    ) -> int:
        """Store the user turn once (T12a): a retry of the SAME prompt reuses the row."""
        turns = self.store.turns(session_id)
        if (
            turns
            and turns[-1]["role"] == "user"
            and turns[-1]["text"] == prompt
            and turns[-1].get("capability") == capability
        ):
            return int(turns[-1]["idx"]) + 1
        idx = self.store.next_turn_idx(session_id)
        self.store.append_turn(
            session_id,
            idx,
            "user",
            prompt,
            executor_id="",
            stop="done",
            owner=owner,
            capability=capability,
        )
        return idx + 1

    async def _attempt_with_lease_guard(
        self,
        session_id: str,
        spec: Any,
        need: Need,
        prompt: str,
        failed: list[str],
        on_event: OnEvent | None,
        owner: str,
        run_id: str | None,
        lost: asyncio.Event,
    ) -> tuple[TurnResult, bool]:
        """H-03: stop an in-flight executor when another worker takes the session."""
        attempt = asyncio.ensure_future(
            self._attempt(session_id, spec, need, prompt, failed, on_event, owner, run_id)
        )
        lost_wait = asyncio.ensure_future(lost.wait())
        try:
            await asyncio.wait({attempt, lost_wait}, return_when=asyncio.FIRST_COMPLETED)
            if lost.is_set():
                raise SessionBusy(f"session {session_id} lease lost")
            return attempt.result()
        finally:
            lost_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await lost_wait
            if not attempt.done():
                attempt.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await attempt

    def _account_session_cost(
        self, session_id: str, executor_id: str, result: TurnResult, resumed: bool
    ) -> TurnResult:
        usage = result.usage
        if usage.session_cost_usd is None:
            return result
        native_id = result.native_session_id
        if not native_id and resumed:
            native = self.store.get_native(session_id, executor_id) or {}
            native_id = native.get("native_id")
        previous = (
            self.store.previous_session_cost(session_id, executor_id, native_id)
            if native_id
            else None
        )
        if usage.cost_usd is None:
            current = usage.session_cost_usd
            delta = current - previous if previous is not None and current >= previous else current
            usage = usage.model_copy(update={"cost_usd": delta})
        return result.model_copy(update={"usage": usage, "native_session_id": native_id})

    async def _attempt(
        self,
        session_id: str,
        spec: Any,
        need: Need,
        prompt: str,
        failed: list[str],
        on_event: OnEvent | None,
        owner: str,
        run_id: str | None,
    ) -> tuple[TurnResult, bool]:
        executor = self.executors[spec.id]
        if spec.kind == "web_app":
            native = self.store.get_native(session_id, spec.id)
            if native and native.get("native_id"):
                from .executors.web_app.protocol import validate_conversation_id

                try:
                    validate_conversation_id(spec.profile, str(native["native_id"]))
                except ValueError:
                    self.store.set_native(session_id, spec.id, "", -1, owner=owner)
        req = await self._build_request(session_id, spec, need, prompt, failed)
        tool_seen = False

        def tracked(event: Event) -> None:
            nonlocal tool_seen
            if event.kind == "tool":
                tool_seen = True
            if on_event is not None:
                on_event(event)

        started = self._clock()
        result = await executor.run(req, tracked)
        if (
            result.error_kind == "plugin_mcp_auth"
            and not req.isolate_plugins
            and not result.text
            and not tool_seen
            and spec.kind == "cli"
            and spec.profile in ("codex", "claude")
        ):
            elapsed = max(0.0, self._clock() - started)
            remaining = max(1, int(req.timeout_s - elapsed))
            isolated = req.model_copy(update={"isolate_plugins": True, "timeout_s": remaining})
            return await executor.run(isolated, on_event), bool(req.native_session_id)
        if result.stop == Stop.ERROR and req.native_session_id and stale_session(result.error):
            self.store.set_native(session_id, spec.id, "", -1, owner=owner)  # invalidate (T12a)
            fresh = await self._build_request(session_id, spec, need, prompt, failed)
            return await executor.run(fresh, on_event), False
        return result, bool(req.native_session_id)

    async def _build_request(
        self, session_id: str, spec: Any, need: Need, prompt: str, failed: list[str]
    ) -> TurnRequest:
        session = self.store.get_session(session_id) or {}
        turns = self.store.turns(session_id, since_idx=0)[:-1]  # exclude current user turn
        interrupted = bool(failed) and need.capability == Capability.CODE
        git_text = (
            await git_state_of(self._git, Path(session.get("workdir", ".")))
            if need.capability == Capability.CODE or interrupted
            else ""
        )
        native = self.store.get_native(session_id, spec.id)
        return build_request(
            session, spec, need, prompt, turns, git_text, interrupted, self.config, native
        )

    def _sole_usable(
        self, executing: Any, need: Need, tier: Tier | None = None, specs: list[Any] | None = None
    ) -> bool:
        """Only ONE usable executor for THIS need's capability/filters (T12a)."""
        target = specs if specs is not None else [e.spec for e in self.executors.values()]
        usable = [s for s in target if self._usable(s, need, tier)]
        return len(usable) == 1 and usable[0].id == executing.id

    def _usable(self, spec: Any, need: Need | None = None, tier: Tier | None = None) -> bool:
        if not getattr(spec, "enabled", True):
            return False
        is_active_at = getattr(spec, "is_active_at", None)
        if callable(is_active_at) and not is_active_at(self._clock()):
            return False
        executor = self.executors.get(spec.id)
        if executor is None or not executor.available() or not self.quota.available(spec):
            return False
        if need is None:
            return True
        paid_blocked = spec.cost == CostClass.PAID and not self.config.tier_policy.allow_paid
        tier_blocked = tier is not None and need.executor_id is None and spec.tier < tier
        if paid_blocked or tier_blocked:
            return False
        return (
            need.capability in spec.capabilities
            and (need.avoid_family is None or spec.family != need.avoid_family)
            and spec.id not in need.exclude
            and (
                need.executor_id == spec.id
                or skill_allowed(spec, need.skills, self.config.skill_routing.aliases)
            )
        )

    async def _finish(
        self,
        session_id: str,
        spec: Any,
        result: TurnResult,
        switched_from: list[str],
        assistant_idx: int,
        resumed: bool,
        on_event: OnEvent | None,
        need: Need | None = None,
        owner: str | None = None,
        run_id: str | None = None,
    ) -> Reply:
        self.store.append_turn(
            session_id,
            assistant_idx,
            "assistant",
            result.text,
            executor_id=spec.id,
            stop=result.stop.value,
            subagent_role=need.role if need else None,
            owner=owner,
            executor_kind=spec.kind,
            capability=need.capability.value if need else None,
            truncated=result.truncated,
        )
        warnings = advance_native(
            self.store, session_id, spec, result, assistant_idx, resumed, owner=owner
        )
        for warn in warnings:
            self._emit(on_event, Event(kind="status", text=warn))
        session = self.store.get_session(session_id) or {}
        turns = self.store.turns(session_id, since_idx=0)  # full history (T12a off-by-one)
        with contextlib.suppress(asyncio.CancelledError):
            await self._safe_compact(session, turns, owner, run_id)
        self._emit(on_event, Event(kind="status", text=f"{spec.id}: done"))
        native_row = self.store.get_native(session_id, spec.id)
        native_sid = result.native_session_id
        if not native_sid and native_row and native_row.get("native_id"):
            native_sid = str(native_row["native_id"])
        if resumed:
            continuity_mode = "native_resume"
        elif switched_from:
            continuity_mode = "handoff"
        else:
            continuity_mode = "fresh"
        return Reply(
            text=result.text,
            executor_id=spec.id,
            stop=Stop.DONE,
            switched_from=switched_from,
            turn_idx=assistant_idx,
            session_id=session_id,
            native_session_id=native_sid,
            continuity_mode=continuity_mode,
            served_model=result.served_model,
            served_model_reason=result.served_model_reason,
            family=spec.family,
            truncated=result.truncated,
        )

    async def _safe_compact(
        self,
        session: dict[str, Any],
        turns: list[dict[str, Any]],
        owner: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Compaction is best-effort: a summarizer failure keeps the reply intact (T12a)."""
        with contextlib.suppress(Exception):
            wd = Path(str(session.get("workdir", ".")))
            summarizer = make_summarizer(
                self.config, self.executors, self.quota, self._usable, wd, run_id
            )
            compacted = await maybe_compact(session, turns, self.config.handoff, summarizer)
            if compacted is not None:
                self.store.set_summary(str(session["id"]), *compacted, owner=owner)

    def _emit(self, on_event: OnEvent | None, event: Event) -> None:
        with contextlib.suppress(Exception):
            if on_event is not None:
                on_event(event)

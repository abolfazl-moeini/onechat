"""Quota bookkeeping (Plan 02 §8 / T10): retry-after parsing, rolling windows, cooldowns.

The K1 statistical window is SQLite-backed (survives restarts); only QUOTA and TIMEOUT
count as backend failures — ERROR is our own fault and never blacklists a backend.
A *sole usable* executor is never cooled down for a statistical failure (there is
nowhere to fail over to); a provider-declared retry-after or a structural error still
cools it, because retrying immediately cannot help.
"""

from __future__ import annotations

import calendar
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import CliProfile, CooldownPolicy
from .contracts import ExecutorSpec, Stop, TurnResult
from .store import Store

BACKOFF_STRIKES = [60, 300, 1800, 7200]
AUTH_COOLDOWN_S = 24 * 3600
_RPM_WINDOW_S = 60
_RPD_WINDOW_S = 86400
_FAILURE_STOPS = ("quota", "timeout")

_ABSOLUTE_RE = re.compile(r"resets? at (\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2}))", re.I)
_UNITS = r"days?|hours?|minutes?|mins?|seconds?|secs?|ms|h|m|s"
_RELATIVE_RE = re.compile(
    rf"(?:try again|retry|wait|resets?)\s*(?:in|after)?\s*"
    rf"((?:\d+(?:\.\d+)?\s*(?:{_UNITS})\b[\s,]*)+)",
    re.I,
)
_DURATION_PART = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNITS})\b", re.I)
_UNIT_SECONDS = {
    "d": 86400,
    "h": 3600,
    "m": 60,
    "s": 1,
    "ms": 0.001,
}
_LOCAL_RESET = re.compile(
    r"\b(?:resets?|try again at|available again at)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
    r"(?![\w:])(?:\s*\(([^)]+)\))?",
    re.I,
)
_EPOCH_PIPE_RE = re.compile(r"usage limit reached\|(\d{9,13})\b", re.I)
_RETRY_DELAY_RE = re.compile(
    r"""retry[_ ]?(?:delay|after)["']?\s*[:=]\s*["']?(\d+(?:\.\d+)?)\s*(ms|s)?\b""", re.I
)
_NAMED_DATE_RE = re.compile(
    r"\b(?:resets?(?: at)?|try again at|available again at)\s+"
    r"([A-Za-z]{3})\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?"
    r"[,]?\s+(\d{1,2}):(\d{2})\s*(am|pm)(?:\s*\(([^)]+)\))?",
    re.I,
)
_KEYWORDS = (
    "try again",
    "retry",
    "resets",
    "usage limit",
    "rate limit",
    "quota",
    "wait",
    "available again",
)
MAX_RETRY_AFTER_S = 30 * 86400


def parse_retry_after(text: str, now: datetime) -> int | None:
    """Extract a retry delay from quota error text. Returns seconds, or None (T10:
    durations are anchored to a retry/wait phrase, so window specs like '1000/1h'
    are never mistaken for delays; invalid absolute stamps never raise)."""
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    lowered = text.lower()
    if not any(marker in lowered for marker in _KEYWORDS):
        return None
    absolute = _ABSOLUTE_RE.search(text)
    if absolute:
        reset = _parse_iso(absolute.group(1))
        if reset is not None:
            return min(max(int((reset - now).total_seconds()), 0), MAX_RETRY_AFTER_S)
    special = _structured_delay(text, now)
    if special is not None:
        return special
    relative = _relative_from_phrase(text)
    return relative if relative is not None else _local_reset_delay(text, now)


def _structured_delay(text: str, now: datetime) -> int | None:
    epoch = _EPOCH_PIPE_RE.search(text)
    if epoch:
        stamp = int(epoch.group(1))
        seconds = stamp / 1000 if stamp > 100_000_000_000 else stamp
        return min(MAX_RETRY_AFTER_S, max(0, math.ceil(seconds - now.timestamp())))
    delay = _RETRY_DELAY_RE.search(text)
    if delay:
        value = float(delay.group(1)) / (1000 if (delay.group(2) or "").lower() == "ms" else 1)
        return math.ceil(min(value, MAX_RETRY_AFTER_S))
    return _named_date_delay(text, now)


def _named_date_delay(text: str, now: datetime) -> int | None:
    match = _NAMED_DATE_RE.search(text)
    if not match:
        return None
    month, day, year, hour, minute, meridiem, zone = match.groups()
    months = {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
    try:
        tz = ZoneInfo(zone or "UTC")
        local = now.astimezone(tz)
        h = int(hour)
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if meridiem.lower() == "pm" else 0)
        args = (months[month.lower()], int(day), h, int(minute))
        reset = datetime(int(year) if year else local.year, *args, tzinfo=tz)
        if not year and (now - reset).total_seconds() > 86400:
            reset = datetime(local.year + 1, *args, tzinfo=tz)
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        return None
    return min(MAX_RETRY_AFTER_S, max(0, math.ceil(reset.timestamp() - now.timestamp())))


def _parse_iso(stamp: str) -> datetime | None:
    try:
        reset = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=UTC)
    return reset


def _relative_from_phrase(text: str) -> int | None:
    phrase = _RELATIVE_RE.search(text)
    if not phrase:
        return None
    total = 0.0
    for number, unit in _DURATION_PART.findall(phrase.group(1)):
        unit = unit.lower()
        scale = _UNIT_SECONDS.get(unit) or _UNIT_SECONDS[unit[0]]
        total += float(number) * scale
    return math.ceil(min(total, MAX_RETRY_AFTER_S)) if total > 0 else None


def _local_reset_delay(text: str, now: datetime) -> int | None:
    """Adapted from sideboard (Apache-2.0). Resolve resets on the local calendar."""
    match = _LOCAL_RESET.search(text)
    if not match:
        return None
    hour, minute, meridiem, zone = match.groups()
    if minute is None and meridiem is None:
        return None
    h, m = int(hour), int(minute or 0)
    if m > 59 or (meridiem and not 1 <= h <= 12) or (not meridiem and h > 23):
        return None
    if meridiem:
        h = h % 12 + (12 if meridiem.lower() == "pm" else 0)
    try:
        tz = ZoneInfo(zone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return None
    now = now if now.tzinfo else now.replace(tzinfo=UTC)
    local = now.astimezone(tz)
    day = local.date()
    reset = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
    delta = (reset.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    if abs(delta) <= 60:
        return 0
    if delta < 0:
        day += timedelta(days=1)
        reset = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
        delta = (reset.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    return min(max(0, math.ceil(delta)), MAX_RETRY_AFTER_S)


def _utc_now_ts() -> float:
    return datetime.now(UTC).timestamp()


class QuotaBook:
    """Rolling-window usage limits + cooldowns, backed by the Store."""

    def __init__(
        self,
        store: Store,
        clock: Callable[[], float] = _utc_now_ts,
        policy: CooldownPolicy | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._policy = policy or CooldownPolicy()

    def _statistically_failing(self, executor_id: str) -> bool:
        """SQLite-backed K1 window (T10): failure rate over recent stops."""
        now = self._clock()
        stops = self._store.recent_stops(executor_id, now - self._policy.window_s)
        if len(stops) < self._policy.min_requests:
            return False
        failures = sum(1 for stop in stops if stop.lower() in _FAILURE_STOPS)
        return failures / len(stops) >= self._policy.failure_rate

    def available(self, spec: ExecutorSpec) -> bool:
        cooldown = self._store.get_cooldown(spec.id)
        if cooldown and cooldown["until_ts"] > self._clock():
            return False
        now = self._clock()
        within_rpm = (
            spec.limits.rpm is not None
            and self._store.usage_count(spec.id, now - _RPM_WINDOW_S) >= spec.limits.rpm
        )
        within_rpd = (
            spec.limits.rpd is not None
            and self._store.usage_count(spec.id, now - _RPD_WINDOW_S) >= spec.limits.rpd
        )
        return not (within_rpm or within_rpd)

    def earliest_available(
        self, specs: list[ExecutorSpec], now: float | None = None
    ) -> float | None:
        """Min future expiry across specs, where each spec needs ALL blockers cleared."""
        now = self._clock() if now is None else now
        ready = [t for spec in specs if (t := self._spec_ready_at(spec, now)) is not None]
        return min(ready) if ready else None

    def _spec_ready_at(self, spec: ExecutorSpec, now: float) -> float | None:
        blockers: list[float] = []
        cooldown = self._store.get_cooldown(spec.id)
        if cooldown and cooldown["until_ts"] > now:
            blockers.append(float(cooldown["until_ts"]))
        for window_s, limit in (
            (_RPM_WINDOW_S, spec.limits.rpm),
            (_RPD_WINDOW_S, spec.limits.rpd),
        ):
            if limit is None:
                continue
            count = self._store.usage_count(spec.id, now - window_s)
            if count < limit:
                continue
            release_ts = self._store.nth_oldest_usage_ts(
                spec.id, now - window_s, offset=count - limit
            )
            if release_ts is not None:
                blockers.append(release_ts + window_s)
        return max(blockers) if blockers else None

    def reserve(self, spec: ExecutorSpec, session_id: str, run_id: str | None) -> int | None:
        """Atomically reserve an rpm/rpd slot before dispatch."""
        return self._store.reserve_usage(
            self._clock(),
            spec.id,
            session_id,
            run_id,
            rpm=spec.limits.rpm,
            rpd=spec.limits.rpd,
        )

    def release(self, usage_id: int | None) -> None:
        if usage_id is not None:
            self._store.release_usage(usage_id)

    def record(
        self,
        spec: ExecutorSpec,
        result: TurnResult,
        session_id: str,
        run_id: str | None,
        sole_usable: bool = False,
        all_specs: list[ExecutorSpec] | None = None,
        profiles: dict[str, CliProfile] | None = None,
        usage_id: int | None = None,
        started_at: float | None = None,
    ) -> None:
        now = self._clock()
        if usage_id is not None:
            self._store.finalize_usage(
                usage_id,
                result.usage.input_tokens,
                result.usage.output_tokens,
                result.usage.cost_usd,
                result.stop.value,
                cache_read_tokens=result.usage.cache_read_tokens,
                cache_write_tokens=result.usage.cache_write_tokens,
                session_cost_usd=result.usage.session_cost_usd,
                native_id=result.native_session_id,
                cost_class=spec.cost.value,
                cost_status=result.usage.cost_status,
                provider_record_id=result.usage.provider_record_id,
                served_model=getattr(result, "served_model", None),
            )
        else:
            self._store.record_usage(
                ts=now,
                executor_id=spec.id,
                session_id=session_id,
                run_id=run_id,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                cost_usd=result.usage.cost_usd,
                stop=result.stop.value,
                cache_read_tokens=result.usage.cache_read_tokens,
                cache_write_tokens=result.usage.cache_write_tokens,
                session_cost_usd=result.usage.session_cost_usd,
                native_id=result.native_session_id,
                cost_class=spec.cost.value,
                cost_status=result.usage.cost_status,
                provider_record_id=result.usage.provider_record_id,
                served_model=getattr(result, "served_model", None),
            )
        if result.stop == Stop.DONE:
            if started_at is None:
                self._store.clear_cooldown(spec.id)
            else:
                self._store.clear_cooldown_if_not_newer(spec.id, started_at)
            self._clear_sibling_cooldown(spec, all_specs, profiles, started_at)
            return
        if result.stop == Stop.AUTH:
            until_ts = now + self._policy.auth_cooldown_s
            self._store.set_cooldown(spec.id, until_ts, 1, "auth")
            self._propagate_sibling_cooldown(spec, until_ts, "auth", all_specs, profiles)
            return
        if result.stop in (Stop.QUOTA, Stop.TIMEOUT, Stop.ERROR):
            self._backend_failure(spec, result, now, sole_usable, all_specs, profiles)

    def _clear_sibling_cooldown(
        self,
        spec: ExecutorSpec,
        all_specs: list[ExecutorSpec] | None,
        profiles: dict[str, CliProfile] | None,
        started_at: float | None = None,
    ) -> None:
        if not self._policy.share_profile_cooldown or not all_specs or not spec.profile:
            return
        prof = (profiles or {}).get(spec.profile)
        if not prof or not prof.share_cooldown:
            return
        for s in all_specs:
            if s.id != spec.id and s.profile == spec.profile and s.env == spec.env:
                if started_at is None:
                    self._store.clear_cooldown(s.id)
                else:
                    self._store.clear_cooldown_if_not_newer(s.id, started_at)

    def _is_structural_error(
        self,
        spec: ExecutorSpec,
        result: TurnResult,
        profiles: dict[str, CliProfile] | None,
    ) -> bool:
        if spec.kind != "cli" or result.stop != Stop.ERROR:
            return False
        err = (result.error or "").strip().lower()
        if not err:
            return True
        prof = (profiles or {}).get(spec.profile) if spec.profile else None
        if prof and any(p.lower() in err for p in prof.unavailable_patterns):
            return True
        markers = (
            "connection refused",
            "not running",
            "cannot connect",
            "no output",
            "remote debugging",
            "cdp",
        )
        return any(m in err for m in markers)

    def _propagate_sibling_cooldown(
        self,
        spec: ExecutorSpec,
        until_ts: float,
        reason: str,
        all_specs: list[ExecutorSpec] | None,
        profiles: dict[str, CliProfile] | None,
    ) -> None:
        if not self._policy.share_profile_cooldown or not all_specs or not spec.profile:
            return
        prof = (profiles or {}).get(spec.profile)
        if not prof or not prof.share_cooldown:
            return
        siblings = [
            s
            for s in all_specs
            if s.id != spec.id and s.profile == spec.profile and s.env == spec.env
        ]
        if not siblings:
            return
        usable_now = [
            s
            for s in all_specs
            if s.enabled
            and self.available(s)
            and bool(s.capabilities & spec.capabilities)
            and s.tier >= spec.tier
        ]
        if len(usable_now) <= len(siblings) + 1 and all(
            s.id == spec.id or s in siblings for s in usable_now
        ):
            return
        for sib in siblings:
            self._store.set_cooldown(sib.id, until_ts, 1, reason)

    def _record_immediate_failure(
        self,
        spec: ExecutorSpec,
        result: TurnResult,
        now: float,
        sole_usable: bool,
        all_specs: list[ExecutorSpec] | None,
        profiles: dict[str, CliProfile] | None,
    ) -> bool:
        if result.stop == Stop.QUOTA and result.retry_after_s is not None:
            until_ts = self._store.record_cooldown_failure(
                spec.id,
                now,
                max(0, result.retry_after_s),
                [],
                "quota",
            )
            self._propagate_sibling_cooldown(spec, until_ts, "quota", all_specs, profiles)
            return True
        if result.error_kind == "billing_credits":
            self._store.set_cooldown_at_least(
                spec.id, now, self._policy.quota_cooldown_s, "billing"
            )
            return True
        if result.error_kind in (
            "pre_send_transient",
            "waf_html",
            "context_overflow",
            "runner_local",
            "plugin_mcp_auth",
        ):
            return True
        if result.error_kind == "proxy_auth":
            self._store.set_cooldown_at_least(
                spec.id, now, self._policy.proxy_auth_cooldown_s, "proxy_auth"
            )
            return True
        if result.error_kind == "model_unavailable":
            if not sole_usable and self._policy.error_cooldown_s > 0:
                self._store.set_cooldown_at_least(
                    spec.id, now, self._policy.error_cooldown_s, "model_unavailable"
                )
            return True
        return False

    def _backend_failure(
        self,
        spec: ExecutorSpec,
        result: TurnResult,
        now: float,
        sole_usable: bool,
        all_specs: list[ExecutorSpec] | None = None,
        profiles: dict[str, CliProfile] | None = None,
    ) -> None:
        if self._record_immediate_failure(spec, result, now, sole_usable, all_specs, profiles):
            return
        existing = self._store.get_cooldown(spec.id) or {}
        is_structural = (
            result.error_kind == "structural_local"
            and spec.kind in ("cli", "gemini_desktop", "web_app")
        ) or (
            result.error_kind in (None, "other")
            and self._is_structural_error(spec, result, profiles)
        )
        if sole_usable and (spec.kind in ("gemini_desktop", "web_app") or not is_structural):
            return
        demonstrated = int(existing.get("strikes") or 0) >= 1
        needs_gate = self._policy.min_requests > 1 and not is_structural
        if needs_gate and not demonstrated and not self._statistically_failing(spec.id):
            return
        if result.stop == Stop.ERROR:
            if not is_structural:
                return
            base_delay = self._policy.error_cooldown_s
            reason = "error"
        elif result.stop == Stop.TIMEOUT:
            base_delay = self._policy.timeout_cooldown_s
            reason = "timeout"
        else:
            base_delay = self._policy.quota_cooldown_s
            reason = "quota"
        if base_delay <= 0 and not self._policy.backoff_strikes:
            return
        until_ts = self._store.record_cooldown_failure(
            spec.id, now, base_delay, list(self._policy.backoff_strikes), reason
        )
        self._propagate_sibling_cooldown(spec, until_ts, reason, all_specs, profiles)

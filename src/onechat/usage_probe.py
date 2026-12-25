"""Adapted from sideboard (Apache-2.0) and paradev (MIT). Offline-injectable quota probes."""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .macos_keychain import (
    claude_keychain_service_name,
    decode_mac_keychain_secret,
    read_mac_keychain,
)

CODEX_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"
_UNAUTH_BACKOFF_S = (1800, 3600, 7200)
Status = Literal["live", "token_stale", "token_expired", "unavailable"]
Fetch = Callable[[str, dict[str, str]], tuple[int, dict]]


class UsageWindow(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    name: str
    used_percent: float = Field(ge=0)
    reset_at: float | None = None
    applies_to_all: bool = True


class PlanQuotaSnapshot(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    provider: Literal["codex", "claude"]
    status: Status = "live"
    account_key: tuple[str | None, str | None] = (None, None)
    windows: list[UsageWindow] = Field(default_factory=list)
    blocked: bool | None = None
    has_credits: bool | None = None
    unlimited: bool | None = None
    checked_at: float


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _reset(window: dict, now: float) -> float | None:
    absolute = _number(window.get("reset_at"))
    delay = _number(window.get("reset_after_seconds"))
    if absolute is not None:
        return absolute
    return now + delay if delay is not None else None


def _codex_windows(limits: dict, prefix: str, now: float) -> list[UsageWindow]:
    windows = []
    for key in ("primary_window", "secondary_window"):
        window = _mapping(limits.get(key))
        used = _number(window.get("used_percent"))
        if used is not None:
            windows.append(
                UsageWindow(name=prefix + key, used_percent=used, reset_at=_reset(window, now))
            )
    return windows


def parse_codex_usage(
    data: dict, *, now: float, account_key: tuple[str | None, str | None] = (None, None)
) -> PlanQuotaSnapshot:
    limits = _mapping(data.get("rate_limit"))
    windows = _codex_windows(limits, "", now)
    blocked = limits.get("limit_reached") is True or limits.get("allowed") is False
    raw_extras = data.get("additional_rate_limits")
    for idx, extra in enumerate(raw_extras if isinstance(raw_extras, list) else ()):
        extra = _mapping(extra)
        name = str(extra.get("limit_name") or extra.get("metered_feature") or f"additional_{idx}")
        extra_limits = _mapping(extra.get("rate_limit"))
        if extra_limits.get("limit_reached") is True or extra_limits.get("allowed") is False:
            blocked = True
        windows.extend(_codex_windows(extra_limits, name + ":", now))
    credits = _mapping(data.get("credits"))
    return PlanQuotaSnapshot(
        provider="codex",
        status="live" if windows else "unavailable",
        checked_at=now,
        account_key=account_key,
        windows=windows,
        blocked=blocked,
        has_credits=_bool(credits.get("has_credits")),
        unlimited=_bool(credits.get("unlimited")),
    )


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _iso_time(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def parse_claude_usage(data: dict, *, now: float) -> PlanQuotaSnapshot:
    windows = []
    for key, raw in data.items():
        if not isinstance(raw, dict):
            continue
        used = _number(raw.get("utilization"))
        if used is None:
            continue
        specific = ":" in key or any(model in key.lower() for model in ("sonnet", "opus", "haiku"))
        windows.append(
            UsageWindow(
                name=key,
                used_percent=used,
                reset_at=_iso_time(raw.get("resets_at")),
                applies_to_all=not specific,
            )
        )
    return PlanQuotaSnapshot(
        provider="claude",
        status="live" if windows else "unavailable",
        checked_at=now,
        windows=windows,
        blocked=any(w.applies_to_all and w.used_percent >= 100 for w in windows),
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(url: str, headers: dict[str, str]) -> tuple[int, dict]:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
            data = json.loads(response.read(1_048_576))
            return response.status, _mapping(data)
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _credentials(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as file:
            return _mapping(json.loads(file.read(1_048_576)))
    except (OSError, ValueError):
        return {}


def _epoch_seconds(value: object) -> float | None:
    n = _number(value)
    return n / 1000 if n is not None and n > 100_000_000_000 else n


class UsageProbe:
    """Explicit, read-only probes. Credentials never appear in snapshots or errors."""

    def __init__(
        self,
        fetch: Fetch = _fetch,
        clock: Callable[[], float] = time.time,
        *,
        allow_env_token: bool = False,
        use_keychain: bool = False,
        keychain_reader: Callable[[str], str | None] | None = None,
    ) -> None:
        self._fetch = fetch
        self._clock = clock
        self._allow_env_token = allow_env_token
        self._use_keychain = use_keychain
        self._keychain_reader = keychain_reader or read_mac_keychain
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str], tuple[PlanQuotaSnapshot, float, float]] = {}
        self._last_good: dict[tuple[str, str, str], PlanQuotaSnapshot] = {}
        self._inflight: dict[tuple[str, str, str], threading.Event] = {}
        self._unauth_counts: dict[tuple[str, str, str], int] = {}
        self._live_keys: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._auth_gen = 0

    def codex(self, config_dir: Path, *, force: bool = False) -> PlanQuotaSnapshot:
        """Read-only synchronous probe; wrap with asyncio.to_thread in async callers."""
        return self._cached("codex", config_dir, force)

    def claude(self, config_dir: Path, *, force: bool = False) -> PlanQuotaSnapshot:
        """Read-only synchronous probe; wrap with asyncio.to_thread in async callers."""
        return self._cached("claude", config_dir, force)

    def clear_auth_backoff(self) -> None:
        with self._lock:
            self._auth_gen += 1
            self._unauth_counts.clear()
            self._live_keys.clear()
            for key, (snapshot, _, _) in list(self._cache.items()):
                if snapshot.status in ("token_expired", "token_stale"):
                    del self._cache[key]

    def _maybe_keychain(self, provider: str, path: Path) -> dict | None:
        if provider != "claude" or not self._use_keychain:
            return {}
        data = _mapping(_credentials(path / ".credentials.json").get("claudeAiOauth"))
        env_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") if self._allow_env_token else None
        if env_token or data.get("accessToken"):
            return {}
        return self._keychain_credentials(path)

    def _fingerprint(self, provider: str, path: Path, kc_creds: dict | None = None) -> str:
        if provider == "codex":
            data = _credentials(path / "auth.json")
            tokens = _mapping(data.get("tokens"))
            api_mode = bool(
                os.environ.get("OPENAI_API_KEY")
                or (data.get("OPENAI_API_KEY") and not tokens.get("access_token"))
            )
            parts = (
                data.get("email"),
                tokens.get("account_id"),
                tokens.get("access_token"),
                api_mode,
            )
            raw = "|".join(str(part) for part in parts)
        else:
            data = _mapping(_credentials(path / ".credentials.json").get("claudeAiOauth"))
            env_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") if self._allow_env_token else ""
            api_mode = bool(
                os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_BASE_URL")
            )
            kc_token = "unavailable" if kc_creds is None else kc_creds.get("accessToken")
            raw = f"{env_token}|{data.get('accessToken') or kc_token}|{api_mode}"
        return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:16]

    def _cached(self, provider: str, path: Path, force: bool) -> PlanQuotaSnapshot:
        resolved = str(path.expanduser().resolve())
        if provider == "claude" and self._use_keychain and not force:
            data = _mapping(_credentials(Path(resolved) / ".credentials.json").get("claudeAiOauth"))
            env_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") if self._allow_env_token else None
            api_mode = bool(
                os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_BASE_URL")
            )
            if not env_token and not api_mode and not data.get("accessToken"):
                with self._lock:
                    live_key = self._live_keys.get((provider, resolved))
                    live_entry = self._cache.get(live_key) if live_key else None
                    if (
                        live_entry
                        and live_entry[0].status == "live"
                        and self._clock() < live_entry[1]
                    ):
                        return live_entry[0]
        kc_creds = self._maybe_keychain(provider, Path(resolved))
        key = (provider, resolved, self._fingerprint(provider, Path(resolved), kc_creds))
        while True:
            with self._lock:
                now = self._clock()
                cached = self._cache.get(key)
                if cached:
                    snapshot, fresh_until, backoff_until = cached
                    if now < backoff_until or (not force and now < fresh_until):
                        return snapshot
                waiting = self._inflight.get(key)
                if waiting is None:
                    event = self._inflight[key] = threading.Event()
                    started_gen = self._auth_gen
                    break
            if not waiting.wait(timeout=15.0):
                return PlanQuotaSnapshot(
                    provider=provider, status="unavailable", checked_at=self._clock()
                )
            force = False
        try:
            snapshot, code = self._probe(provider, Path(resolved), now, kc_creds=kc_creds)
            transient = code == 429 or code >= 500
            backoff = now + 300 if transient else now
            with self._lock:
                fresh = now + 90
                if code in (401, 403):
                    if started_gen != self._auth_gen:
                        return snapshot
                    count = self._unauth_counts.get(key, 0) + 1
                    self._unauth_counts[key] = count
                    backoff = now + _UNAUTH_BACKOFF_S[min(count - 1, len(_UNAUTH_BACKOFF_S) - 1)]
                    fresh = max(fresh, backoff)
                    self._last_good.pop(key, None)
                    self._live_keys.pop((provider, resolved), None)
                elif code == 200:
                    self._unauth_counts.pop(key, None)
                    self._last_good[key] = snapshot
                    if snapshot.status == "live":
                        self._live_keys[(provider, resolved)] = key
                elif transient:
                    good = self._last_good.get(key)
                    if good and (code == 429 or now - good.checked_at <= 1800):
                        snapshot = good
                self._cache[key] = (snapshot, fresh, backoff)
            return snapshot
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()

    def _keychain_credentials(self, path: Path) -> dict | None:
        if not self._use_keychain:
            return {}
        try:
            raw = self._keychain_reader(claude_keychain_service_name(path))
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if raw is None or not raw.strip():
            return None
        try:
            decoded = _mapping(
                _mapping(json.loads(decode_mac_keychain_secret(raw))).get("claudeAiOauth")
            )
        except ValueError:
            return None
        return decoded or None

    def _probe(
        self, provider: str, path: Path, now: float, *, kc_creds: dict | None
    ) -> tuple[PlanQuotaSnapshot, int]:
        empty = PlanQuotaSnapshot(provider=provider, status="token_expired", checked_at=now)
        if provider == "codex":
            data = _credentials(path / "auth.json")
            tokens = _mapping(data.get("tokens"))
            if os.environ.get("OPENAI_API_KEY") or (
                data.get("OPENAI_API_KEY") and not tokens.get("access_token")
            ):
                return empty.model_copy(update={"status": "unavailable"}), 204
            token = tokens.get("access_token")
            account = tokens.get("account_id")
            identity = (data.get("email"), account)
            headers = {"Authorization": f"Bearer {token}"}
            if account:
                headers["chatgpt-account-id"] = str(account)
            url = CODEX_URL
        else:
            if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_BASE_URL"):
                return empty.model_copy(update={"status": "unavailable"}), 204
            data = _mapping(_credentials(path / ".credentials.json").get("claudeAiOauth"))
            env_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") if self._allow_env_token else None
            if not env_token and not data.get("accessToken"):
                if kc_creds is None:
                    return empty.model_copy(update={"status": "unavailable"}), 503
                data = kc_creds
            token = env_token or data.get("accessToken")
            expires = _epoch_seconds(data.get("expiresAt"))
            refresh_expires = _epoch_seconds(data.get("refreshTokenExpiresAt"))
            if expires is not None and expires <= now and not env_token:
                status = (
                    "token_stale" if refresh_expires and refresh_expires > now else "token_expired"
                )
                return empty.model_copy(update={"status": status}), 401
            email = _mapping(_credentials(path / ".claude.json").get("oauthAccount")).get(
                "emailAddress"
            )
            identity = (email if isinstance(email, str) else None, None)
            headers = {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"}
            url = CLAUDE_URL
        if not isinstance(token, str) or not token:
            return empty, 401
        try:
            code, payload = self._fetch(url, headers)
        except (
            OSError,
            ValueError,
            TimeoutError,
            urllib.error.URLError,
            http.client.HTTPException,
        ):
            code, payload = 503, {}
        if code in (401, 403):
            return empty, code
        if code != 200:
            return empty.model_copy(update={"status": "unavailable"}), code
        if not isinstance(payload, dict):
            return empty.model_copy(update={"status": "unavailable"}), 503
        try:
            if provider == "codex":
                snapshot = parse_codex_usage(payload, now=now, account_key=identity)
            else:
                snapshot = parse_claude_usage(payload, now=now).model_copy(
                    update={"account_key": identity}
                )
            return snapshot, 503 if snapshot.status == "unavailable" else code
        except (ValueError, TypeError):
            return empty.model_copy(update={"status": "unavailable"}), 503

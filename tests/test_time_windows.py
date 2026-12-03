"""Unit tests for UTC time-window scheduling (DeepSeek peak hours & GLM-5.3-Flash replacement)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from router_fakes import FakeExecutor

from onechat.config import CliProfile, HandoffConfig, RouterConfig, TierPolicy
from onechat.contracts import (
    Capability,
    CostClass,
    ExecutorSpec,
    Stop,
    Tier,
    TimeWindow,
    TurnResult,
)
from onechat.quota import QuotaBook
from onechat.router import Router
from onechat.selector import Need
from onechat.store import Store


def _ts(hour: int, minute: int) -> float:
    return datetime(2026, 12, 4, hour, minute, tzinfo=UTC).timestamp()


def _spec(
    eid: str,
    *,
    priority: int = 10,
    active_windows: list[TimeWindow] | None = None,
    inactive_windows: list[TimeWindow] | None = None,
) -> ExecutorSpec:
    return ExecutorSpec(
        id=eid,
        kind="cli",
        profile=eid,
        model=eid,
        tier=Tier.HIGH,
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        cost=CostClass.SUBSCRIPTION,
        family="opencode-go",
        priority=priority,
        active_windows=active_windows or [],
        inactive_windows=inactive_windows or [],
    )


def test_time_window_boundaries_utc() -> None:
    w1 = TimeWindow(start="01:00", end="04:00", tz="UTC")
    w2 = TimeWindow(start="06:00", end="10:00", tz="UTC")

    assert w1.contains(_ts(0, 59)) is False
    assert w1.contains(_ts(1, 0)) is True
    assert w1.contains(_ts(3, 59)) is True
    assert w1.contains(_ts(4, 0)) is False

    assert w2.contains(_ts(5, 59)) is False
    assert w2.contains(_ts(6, 0)) is True
    assert w2.contains(_ts(9, 59)) is True
    assert w2.contains(_ts(10, 0)) is False


def test_time_window_ignores_host_local_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Host in Asia/Tehran (UTC+3:30) must still evaluate UTC windows strictly in UTC."""
    monkeypatch.setenv("TZ", "Asia/Tehran")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        w1 = TimeWindow(start="01:00", end="04:00", tz="UTC")
        w2 = TimeWindow(start="06:00", end="10:00", tz="UTC")

        # 01:30 UTC == 05:00 Asia/Tehran (outside 01:00-04:00 local, INSIDE 01:00-04:00 UTC)
        assert w1.contains(_ts(1, 30)) is True
        # 04:30 UTC == 08:00 Asia/Tehran (inside 06:00-10:00 local, OUTSIDE both UTC windows)
        assert w1.contains(_ts(4, 30)) is False
        assert w2.contains(_ts(4, 30)) is False
        # 09:30 UTC == 13:00 Asia/Tehran (outside 06:00-10:00 local, INSIDE 06:00-10:00 UTC)
        assert w2.contains(_ts(9, 30)) is True
    finally:
        monkeypatch.delenv("TZ", raising=False)
        if hasattr(time, "tzset"):
            time.tzset()


def test_time_window_wrap_around_and_validation() -> None:
    wrap = TimeWindow(start="22:00", end="02:00", tz="UTC")
    assert wrap.contains(_ts(21, 59)) is False
    assert wrap.contains(_ts(22, 0)) is True
    assert wrap.contains(_ts(23, 59)) is True
    assert wrap.contains(_ts(1, 59)) is True
    assert wrap.contains(_ts(2, 0)) is False

    end24 = TimeWindow(start="23:00", end="24:00", tz="UTC")
    assert end24.contains(_ts(23, 59)) is True

    with pytest.raises(ValueError):
        TimeWindow(start="25:00", end="01:00")
    with pytest.raises(ValueError):
        TimeWindow(start="01:00", end="01:00")
    with pytest.raises(ValueError):
        TimeWindow(start="01:00", end="02:00", tz="Mars/Olympus")


def test_router_switches_deepseek_to_glm_flash_during_utc_peak(tmp_path: Path) -> None:
    peak_windows = [
        TimeWindow(start="01:00", end="04:00", tz="UTC"),
        TimeWindow(start="06:00", end="10:00", tz="UTC"),
    ]
    deepseek = FakeExecutor(
        _spec("opencode-deepseek-v41-flash", priority=12, inactive_windows=peak_windows),
        [TurnResult(stop=Stop.DONE, text="from-deepseek") for _ in range(5)],
    )
    glm_std = FakeExecutor(
        _spec("opencode-glm-53", priority=13, inactive_windows=peak_windows),
        [TurnResult(stop=Stop.DONE, text="from-glm-53") for _ in range(5)],
    )
    glm_flash = FakeExecutor(
        _spec("opencode-glm-53-flash", priority=12, active_windows=peak_windows),
        [TurnResult(stop=Stop.DONE, text="from-glm-53-flash") for _ in range(5)],
    )

    store = Store(tmp_path / "router.db")
    store.create_session("s-peak", title="peak", workdir=str(tmp_path))
    now_box = [_ts(0, 30)]  # 00:30 UTC: outside peak

    def clock() -> float:
        return now_box[0]

    profiles = {
        eid: CliProfile(
            name=eid, binary="true", new=["{prompt}"], resume=["{prompt}"], parser="codex_jsonl"
        )
        for eid in ("opencode-deepseek-v41-flash", "opencode-glm-53", "opencode-glm-53-flash")
    }
    config = RouterConfig(
        db_path=tmp_path / "router.db",
        executors=[deepseek.spec, glm_std.spec, glm_flash.spec],
        profiles=profiles,
        tier_policy=TierPolicy(allow_paid=False),
        handoff=HandoffConfig(),
    )
    router = Router(
        config=config,
        store=store,
        executors={
            "opencode-deepseek-v41-flash": deepseek,
            "opencode-glm-53": glm_std,
            "opencode-glm-53-flash": glm_flash,
        },
        quota=QuotaBook(store, clock=clock),
        clock=clock,
    )

    # 00:30 UTC -> DeepSeek active (priority 12), GLM-5.3-Flash inactive
    r1 = asyncio.run(router.turn("s-peak", "t1", Need(capability=Capability.CHAT)))
    assert r1.executor_id == "opencode-deepseek-v41-flash"

    # 01:30 UTC -> Peak 1: DeepSeek & GLM-5.3 inactive, GLM-5.3-Flash takes over
    now_box[0] = _ts(1, 30)
    r2 = asyncio.run(router.turn("s-peak", "t2", Need(capability=Capability.CHAT)))
    assert r2.executor_id == "opencode-glm-53-flash"

    # 05:00 UTC -> Between peaks: DeepSeek active again
    now_box[0] = _ts(5, 0)
    r3 = asyncio.run(router.turn("s-peak", "t3", Need(capability=Capability.CHAT)))
    assert r3.executor_id == "opencode-deepseek-v41-flash"

    # 08:00 UTC -> Peak 2: GLM-5.3-Flash takes over
    now_box[0] = _ts(8, 0)
    r4 = asyncio.run(router.turn("s-peak", "t4", Need(capability=Capability.CHAT)))
    assert r4.executor_id == "opencode-glm-53-flash"

    # 10:00 UTC -> Half-open end: DeepSeek active again
    now_box[0] = _ts(10, 0)
    r5 = asyncio.run(router.turn("s-peak", "t5", Need(capability=Capability.CHAT)))
    assert r5.executor_id == "opencode-deepseek-v41-flash"
    store.close()
